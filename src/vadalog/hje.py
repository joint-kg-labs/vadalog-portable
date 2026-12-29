"""Harmful Join Elimination (HJE): a rewriting that removes harmful joins.

T. Baldazzi, L. Bellomarini, E. Sallinger, P. Atzeni, "Eliminating Harmful
Joins in Warded Datalog+/-", RuleML+RR 2021, LNCS 12851.  The algorithm
followed here is the one of sec. 4 of the companion technical report
(arXiv:2103.08588, "iWarded"), with the hu-tree of the SEBD 2022 discussion
paper ("Reasoning in Warded Datalog+/- with Harmful Joins", CEUR 3194).

The isomorphism check of the chase (chase.py) is complete only for programs
without harmful joins (analysis.py).  HJE replaces every harmful join rule

    rho:  A(x1, y1, h), B(x2, y2, h), ...  ->  C(x, z)

by an equivalent set of rules without that join:

  Grounding  (delta1, delta3 of the paper).  A fresh predicate A' holds the
      facts of A whose h is a constant, and a copy of rho reads A' instead of
      A, so the matches of rho on a constant h are preserved by a rule whose
      join is harmless.  Dom(h) is written as a test on
      `nullManagement:isnull`, which the analysis recognises (`dom_guarded`).
  Recognition.  A harmful join rule whose body is isomorphic to the body of
      one already rewritten is folded into it.
  Back-composition.  The matches of rho on a labelled null h are rebuilt by
      unfolding rho, at an atom carrying h, with the *causes of affectedness*
      of that position: the rules that can put a null there.  Unfolding with
      an existential rule (a direct cause) introduces a Skolem constraint
      h = f_sigma,z(body of sigma); unfolding with a rule that only carries
      the null (an indirect cause) replaces the atom with that rule's body.
      The nodes form the hu-tree of rho; a branch closes when the null no
      longer occurs in an affected position, or when its rule folds into an
      ancestor (which is what makes recursive causes terminate).
  Skolem simplification.  Two constraints on the same variable unify their
      arguments when they name the same function and drop the rule when they
      do not (range disjointness); a rule where a constrained variable is
      bound to a constant, or to its own function, never fires and is
      dropped; the remaining constraints are dropped.

Choices this module makes where the sources leave room, or where following
them literally would change the meaning of the program.  Each is marked
"CHOICE" in the code:

  1. Folding goes into fresh definition predicates.  The paper folds a rule
     into its ancestor by replacing the ancestor's body with the ancestor's
     head (and Recognition adds a rule from one head to the other).  Both
     are unsound as soon as that head predicate has another rule: the head
     then holds facts the ancestor's body does not explain.  Here a node of
     the hu-tree that is folded into gets a fresh predicate d(V) defined by
     its *core* -- the atoms carrying the harmful variable or a variable
     bound to a Skolem term, with those constraints -- which is the standard
     condition for unfold/fold.  Definitions nothing folds into are inlined
     away, so the output has the paper's shape wherever folding is not
     involved.
  2. Grounding follows the proof of Theorem 1 of the technical report:
     delta1 and delta3, without renaming the non-cause rules into A' (as
     sec. 4.3 does) and so without delta2 (A' -> A), which then derives
     nothing.  Dom(h) is the test `D = n:isnull(h), D != #T`.
  3. The two-atom form of the paper is reached by moving the two joined
     atoms into a rule of their own, j(v) :- A(x1,y1,h), B(x2,y2,h), whose
     head exports the variables the rest of the rule needs.  A variable
     joining three or more atoms is left alone.  One harmful variable is
     eliminated per pass; a rule left with another harmful join is rewritten
     in the next pass.
  4. The hu-tree unfolds a node with every cause of the selected position,
     depth first, instead of enumerating the concatenations X_ij of cause
     sequences that share a direct cause; the pairings that do not share it
     are exactly the ones Skolem simplification drops (range disjointness).
     The selected atom is the first that carries the harmful variable, or a
     variable bound to a Skolem term, in an affected position.
  5. A Skolem function takes every positive body variable of its rule, as
     f_beta(x1, y1) in the paper.  A constraint on a variable no atom uses
     any more is dropped as soon as it appears, not only at the leaves.
  6. Unsupported cases are left alone, with the warning of analysis.py:
     aggregates, EGDs, a harmful variable in the head or outside the join, a
     null tested by a condition or under negation, a null produced by an
     assignment, a rewritten rule that would leave a head variable unbound,
     and hu-trees or rule counts past the caps below.
"""

import itertools
import time

from . import analysis as ana
from .ast import (Annotation, Atom, Condition, EBinary, ECall, EConst, ESkolem,
                  EUnary, EVar, EAgg, Literal, Rule, TGD, EGD, Var)
from .errors import ResourceExceeded, StaticError
from .values import values_equal

#: Library alias of the `Dom` test written into the grounding rules.
DOM_ALIAS = "hje:"
DOM_LIBRARY = "nullManagement"

MAX_NODES = 4000          # hu-tree nodes per harmful join rule
MAX_DEPTH = 64            # unfoldings along one branch
MAX_PASSES = 4            # rewriting passes over the program
MAX_ISOMORPHISMS = 256    # candidate foldings tried per ancestor
MAX_MATCH_STEPS = 20_000  # elements tried, over all the foldings of one hu-tree
MIN_RULE_BUDGET = 200     # rules the rewriting may add, at least ...
RULE_BUDGET_FACTOR = 4    # ... or this many times the rules of the program


class Unsupported(Exception):
    """This harmful join rule cannot be rewritten; it is kept as it is."""


def _check_clock(deadline):
    """`--timeout` covers the rewriting as well as the chase."""
    if deadline is not None and time.monotonic() > deadline:
        raise ResourceExceeded("ran out of time (--timeout) while eliminating harmful joins")


# --------------------------------------------------------------------------- #
# Results
# --------------------------------------------------------------------------- #

class Report:
    """What the rewriting did, for `run` warnings and `explain --hje`."""

    def __init__(self):
        self.replaced = []        # (original rule repr, [new rule repr, ...])
        self.recognised = []      # (rule repr, rule it was folded into)
        self.skipped = []         # (rule repr, reason, (source, line) of the user's rule)
        self.added_rules = 0
        self.passes = 0

    @property
    def changed(self):
        return bool(self.replaced or self.recognised)


# --------------------------------------------------------------------------- #
# Terms, substitutions, clauses
# --------------------------------------------------------------------------- #

def _key(t):
    return ("v", t.name) if isinstance(t, Var) else ("c", type(t.value).__name__, repr(t.value))


def _same_const(a, b):
    try:
        return type(a.value) is type(b.value) and values_equal(a.value, b.value)
    except Exception:                                  # incomparable values
        return False


class Subst:
    """A substitution built by unification; `fresh` variables bind first, so
    the names of the node being unfolded survive."""

    __slots__ = ("m", "fresh")

    def __init__(self, fresh=()):
        self.m = {}
        self.fresh = set(fresh)

    def walk(self, t):
        while isinstance(t, Var) and t.name in self.m:
            t = self.m[t.name]
        return t

    def unify(self, a, b):
        a, b = self.walk(a), self.walk(b)
        if isinstance(a, Var) and isinstance(b, Var):
            if a.name == b.name:
                return True
            if a.name in self.fresh or b.name not in self.fresh:
                self.m[a.name] = b
            else:
                self.m[b.name] = a
            return True
        if isinstance(a, Var):
            self.m[a.name] = b
            return True
        if isinstance(b, Var):
            self.m[b.name] = a
            return True
        return _same_const(a, b)

    def atom(self, atom):
        return Atom(atom.name, [self.walk(t) for t in atom.terms], atom.line)

    def terms(self, terms):
        return tuple(self.walk(t) for t in terms)

    def expr(self, expr):
        return _map_expr(expr, self._expr_var)

    def _expr_var(self, name):
        t = self.walk(Var(name))
        return EVar(t.name) if isinstance(t, Var) else EConst(t.value)

    def cond(self, cond):
        t = self.walk(Var(cond.var))
        if not isinstance(t, Var):
            # A condition is `VAR op expr`: there is no way to write it about a
            # constant, and it is too rare to rewrite into another shape.
            raise Unsupported("a condition variable would be bound to a constant")
        return Condition(t.name, cond.op, self.expr(cond.expr))


def _map_expr(expr, var_fn):
    cls = expr.__class__
    if cls is EVar:
        return var_fn(expr.name)
    if cls is EConst:
        return expr
    if cls is EBinary:
        return EBinary(expr.op, _map_expr(expr.left, var_fn), _map_expr(expr.right, var_fn))
    if cls is EUnary:
        return EUnary(expr.op, _map_expr(expr.operand, var_fn))
    if cls is ECall:
        return ECall(expr.name, [_map_expr(a, var_fn) for a in expr.args])
    if cls is ESkolem:
        return ESkolem(expr.name, [_map_expr(a, var_fn) for a in expr.args])
    raise Unsupported("aggregates cannot be unfolded")


def _expr_shape(expr, names):
    """The expression with its variables abstracted, plus their names in order."""
    cls = expr.__class__
    if cls is EVar:
        names.append(expr.name)
        return "?"
    if cls is EConst:
        return "c%r" % (expr,)
    if cls is EBinary:
        return "(%s %s %s)" % (_expr_shape(expr.left, names), expr.op,
                               _expr_shape(expr.right, names))
    if cls is EUnary:
        return "(%s %s)" % (expr.op, _expr_shape(expr.operand, names))
    if cls in (ECall, ESkolem):
        tag = "f" if cls is ECall else "#"
        return "%s%s(%s)" % (tag, expr.name,
                             ",".join(_expr_shape(a, names) for a in expr.args))
    if cls is EAgg:
        names.extend(expr.contributors)
        names.extend(expr.group_by)
        return "%s(%s;%d;%d)" % (expr.op, _expr_shape(expr.operand, names),
                                 len(expr.contributors), len(expr.group_by))
    raise Unsupported("cannot read expression %r" % (expr,))


def _cond_vars(cond):
    names = [cond.var]
    _expr_shape(cond.expr, names)
    return names


class Clause:
    """The body of a hu-tree node: positive and negated atoms, conditions, and
    Skolem constraints {variable: (function id, argument terms)}."""

    __slots__ = ("pos", "neg", "conds", "skolem")

    def __init__(self, pos, neg, conds, skolem):
        self.pos = pos
        self.neg = neg
        self.conds = conds
        self.skolem = skolem

    def variables(self):
        out = []
        seen = set()

        def add(name):
            if name not in seen:
                seen.add(name)
                out.append(name)
        for atom in self.pos:
            for v in atom.variables():
                add(v)
        for atom in self.neg:
            for v in atom.variables():
                add(v)
        for cond in self.conds:
            for v in _cond_vars(cond):
                add(v)
        for k, (_f, args) in self.skolem.items():
            add(k)
            for t in args:
                if isinstance(t, Var):
                    add(t.name)
        return out


# --------------------------------------------------------------------------- #
# Causes of affectedness
# --------------------------------------------------------------------------- #

class Cause:
    __slots__ = ("rule", "head_index", "positions", "unsupported", "body_vars")

    def __init__(self, rule, head_index, positions, unsupported, body_vars):
        self.rule = rule
        self.head_index = head_index
        self.positions = positions        # head positions where a null can appear
        self.unsupported = unsupported    # reason, or None
        self.body_vars = body_vars        # Skolem arguments, in order


def index_causes(rules, affected):
    """predicate -> [Cause]: every rule that can put a null into that predicate."""
    by_pred = {}
    for rule in rules:
        if rule.kind != TGD or not rule.head:
            continue
        carrying = ana.null_carrying_vars(rule, affected)
        if not carrying:
            continue
        existential = set(rule.existential_vars)
        harmful = ana.harmful_variables(rule, affected)
        assigned = {c.var for c in rule.assignments}
        unsupported = None
        if rule.aggregates:
            unsupported = "a cause of affectedness has aggregates"
        body_vars = ana._ordered_body_vars(rule.positive)
        for j, atom in enumerate(rule.head):
            positions = set()
            reason = unsupported
            for p, t in enumerate(atom.terms):
                if isinstance(t, Var) and t.name in carrying:
                    positions.add(p)
                    if t.name in assigned and t.name not in existential \
                            and t.name not in harmful:
                        reason = reason or ("a null is produced by an assignment "
                                            "(%s)" % t.name)
            if positions:
                by_pred.setdefault(atom.name, []).append(
                    Cause(rule, j, positions, reason, body_vars))
    return by_pred


# --------------------------------------------------------------------------- #
# The hu-tree
# --------------------------------------------------------------------------- #

class Node:
    """A node of the hu-tree.

    The node stands for the rule  d_parent(head_args) :- core, rest  where
    `core` holds the atoms that carry the harmful variable or a variable bound
    to a Skolem term, with the Skolem constraints, and `rest` the atoms the
    unfolding brought in that carry neither.  When the node is expanded its
    core becomes the body of a definition d_node(V), and its children are the
    unfoldings of that definition: they do not inherit `rest`.
    """

    __slots__ = ("id", "parent", "core", "rest", "head_args", "tracked", "V",
                 "kept", "depth", "children", "fold", "leaf")

    def __init__(self, nid, parent, core, rest, head_args, tracked, depth):
        self.id = nid
        self.parent = parent
        self.core = core
        self.rest = rest
        self.head_args = head_args      # terms of d_parent; None at the root
        self.tracked = tracked          # the harmful variable, renamed
        self.V = None                   # arguments of d_node, once expanded
        self.kept = False               # d_node is a folding target
        self.depth = depth
        self.children = []
        self.fold = None                # (ancestor, its arguments, unmatched core)
        self.leaf = False

    def ancestors(self):
        n = self.parent
        while n is not None:
            yield n
            n = n.parent


class _Fresh:
    def __init__(self, taken):
        self.taken = set(taken)
        self.counter = itertools.count(1)

    def var(self, base):
        base = base.split("_")[0] or "V"
        while True:
            name = "%s_%d" % (base, next(self.counter))
            if name not in self.taken:
                self.taken.add(name)
                return name

    def pred(self, base):
        for n in itertools.count(1):
            name = "%s%d" % (base, n)
            if name not in self.taken:
                self.taken.add(name)
                return name


def _vars_of_atoms(atoms):
    out = set()
    for a in atoms:
        out.update(a.variables())
    return out


def _vars_of_rest(rest):
    out = _vars_of_atoms(rest.pos) | _vars_of_atoms(rest.neg)
    for c in rest.conds:
        out.update(_cond_vars(c))
    return out


class TreeBuilder:
    """Back-composition of one harmful join rule (sec. 4.3 of the report)."""

    def __init__(self, rho, var, affected, causes, fresh, deadline=None):
        self.rho = rho
        self.var = var
        self.affected = affected
        self.causes = causes
        self.fresh = fresh
        self.deadline = deadline
        self.budget = [MAX_MATCH_STEPS]
        self.nodes = []
        self.elements = {}           # node id -> (_elements of its core, count per shape)

    # -- entry ----------------------------------------------------------------- #

    def root(self):
        rho = self.rho
        core = Clause([Atom(a.name, list(a.terms), a.line) for a in rho.positive],
                      [], [], {})
        root = self._node(None, core, Clause([], [], [], {}), None, self.var, 0)
        root.V = self._definition_vars(root)
        return root

    def build(self, keep_root=False):
        root = self.root()
        root.kept = keep_root
        stack = [root]
        while stack:
            _check_clock(self.deadline)
            node = stack.pop()
            if node.parent is not None and self._try_fold(node):
                node.leaf = True
                continue
            pick = self._select(node.core, node.tracked)
            if pick is None:
                node.leaf = True
                continue
            if node.depth >= MAX_DEPTH:
                raise Unsupported("a branch of the hu-tree is longer than %d" % MAX_DEPTH)
            if node.V is None:
                node.V = self._definition_vars(node)
            node.children = self._unfold_all(node, *pick)
            stack.extend(reversed(node.children))
        return root

    def _node(self, parent, core, rest, head_args, tracked, depth):
        if len(self.nodes) >= MAX_NODES:
            raise Unsupported("the hu-tree has more than %d nodes" % MAX_NODES)
        node = Node(len(self.nodes), parent, core, rest, head_args, tracked, depth)
        self.nodes.append(node)
        return node

    # -- which atom to unfold (the selection function of the hu-tree) -------- #

    def _select(self, core, tracked):
        """The (atom, position) of `core` to unfold next, or None for a leaf.

        A node is expanded while the harmful variable still joins two atoms
        only through affected positions, or while a variable bound to a Skolem
        term occurs in an affected position (a "virtual join" that only
        unfolding down to the existential can resolve).  The first such atom
        in body order is taken, so a side of the join is unfolded down to its
        direct cause before the other side.
        """
        aff = self.affected
        constrained = core.skolem
        atoms_with_tracked = set()
        tracked_harmless = False
        for i, atom in enumerate(core.pos):
            for p, t in enumerate(atom.terms):
                if isinstance(t, Var) and t.name == tracked:
                    atoms_with_tracked.add(i)
                    if (atom.name, p) not in aff:
                        tracked_harmless = True
        join = (tracked not in constrained and not tracked_harmless
                and len(atoms_with_tracked) >= 2)
        for i, atom in enumerate(core.pos):
            for p, t in enumerate(atom.terms):
                if isinstance(t, Var) and (
                        (t.name in constrained and (atom.name, p) in aff)
                        or (join and t.name == tracked)):
                    return i, p
        return None

    # -- unfolding ------------------------------------------------------------- #

    def _unfold_all(self, node, index, position):
        # CHOICE (4): every cause of the position, rather than the
        # concatenations of cause sequences sharing a direct cause.
        atom = node.core.pos[index]
        children = []
        for cause in self.causes.get(atom.name, ()):
            if position not in cause.positions:
                continue
            if len(cause.rule.head[cause.head_index].terms) != len(atom.terms):
                continue
            if cause.unsupported:
                raise Unsupported(cause.unsupported)
            child = self._unfold(node, index, cause)
            if child is not None:
                children.append(child)
        return children

    def _unfold(self, node, index, cause):
        sigma = cause.rule
        names = set()
        for a in sigma.head + [l.atom for l in sigma.body]:
            names.update(a.variables())
        for c in sigma.conditions:
            names.update(_cond_vars(c))
        ren = {n: self.fresh.var(n) for n in sorted(names)}
        rv = lambda t: Var(ren[t.name]) if isinstance(t, Var) else t   # noqa: E731
        s = Subst(fresh=ren.values())

        target = node.core.pos[index]
        head = sigma.head[cause.head_index]
        for a, b in zip(target.terms, head.terms):
            if not s.unify(a, rv(b)):
                return None

        skolem = list(node.core.skolem.items())
        # CHOICE (5): the Skolem function takes every positive body variable.
        args = tuple(Var(ren[v]) for v in cause.body_vars)
        head_vars = set(head.variables())
        for z in sigma.existential_vars:
            if z in head_vars:
                # Existential unfolding: the null is f_{sigma,z}(body of sigma).
                skolem.append((ren[z], ((id(sigma), z), args)))
        merged = _merge_skolem(skolem, s)
        if merged is None:
            return None                                # a virtual join
        tracked = s.walk(Var(node.tracked))
        if not isinstance(tracked, Var):
            return None                                # a null is no constant

        interest = set(merged) | {tracked.name}
        core_pos = [s.atom(a) for i, a in enumerate(node.core.pos) if i != index]
        rest_pos = []
        for a in sigma.positive:
            a = s.atom(Atom(a.name, [rv(t) for t in a.terms], a.line))
            (core_pos if set(a.variables()) & interest else rest_pos).append(a)
        neg = [s.atom(Atom(a.name, [rv(t) for t in a.terms], a.line)) for a in sigma.negative]
        conds = [s.cond(Condition(ren[c.var], c.op, _map_expr(c.expr, lambda n: EVar(ren[n]))))
                 for c in sigma.conditions]
        for a in neg:
            if set(a.variables()) & interest:
                raise Unsupported("a cause tests a null under negation")
        for c in conds:
            if set(_cond_vars(c)) & interest:
                raise Unsupported("a cause uses a null in a condition")
        head_args = s.terms(node.V)
        live = _vars_of_atoms(core_pos) | _vars_of_atoms(rest_pos)
        live.update(t.name for t in head_args if isinstance(t, Var))
        core = Clause(_dedupe_atoms(core_pos), [], [], _live_skolem(merged, live))
        rest = Clause(_dedupe_atoms(rest_pos), _dedupe_atoms(neg), _dedupe_conds(conds), {})
        return self._node(node, core, rest, head_args, tracked.name, node.depth + 1)

    # -- definitions and folding ---------------------------------------------- #

    def _definition_vars(self, node):
        """The arguments of d_node: the variables its core shares with the
        node's own rule (its head and its rest).  The harmful variable and the
        variables bound to Skolem terms stay inside, which removes the join."""
        if node.head_args is None:
            outside = _vars_of_atoms(self.rho.head)
        else:
            outside = {t.name for t in node.head_args if isinstance(t, Var)}
        outside |= _vars_of_rest(node.rest)
        return tuple(Var(n) for n in node.core.variables() if n in outside)

    def _try_fold(self, node):
        """Ancestor folding (step 3b), into the ancestor's definition.

        CHOICE (1): the folded atom is d_anc(V), a fresh predicate defined by
        the core of the ancestor, not the ancestor's head."""
        target = self._elements(node)
        for anc in node.ancestors():
            _check_clock(self.deadline)
            fold = self._fold_into(node, target, anc)
            if fold is not None:
                node.fold = fold
                anc.kept = True
                return True
        return False

    def _elements(self, node):
        """The elements of the core of `node`, and how many there are of each
        shape; an ancestor is matched against every node below it."""
        out = self.elements.get(node.id)
        if out is None:
            elements = _elements(node.core)
            counts = {}
            for e in elements:
                shape = _shape(e)
                counts[shape] = counts.get(shape, 0) + 1
            out = self.elements[node.id] = (elements, counts)
        return out

    def _fold_into(self, node, target, anc):
        pattern, needed = self._elements(anc)
        target, available = target
        if any(available.get(k, 0) < n for k, n in needed.items()):
            return None                  # no room for an injective mapping
        root = anc.parent is None
        outside = _vars_of_rest(node.rest)
        outside.update(t.name for t in node.head_args if isinstance(t, Var))
        for tried, (theta, matched) in enumerate(_isomorphisms(pattern, target, self.budget)):
            if tried >= MAX_ISOMORPHISMS:
                return None
            # CHOICE (1): below the root a definition covers only the matches
            # on which the harmful variable is a null, so the harmful variable
            # must fold onto the harmful variable.
            if not root and anc.tracked in theta and theta[anc.tracked] != node.tracked:
                continue
            exported = {theta[v.name] for v in anc.V}
            hidden = set()
            for idx in matched:
                hidden.update(target[idx][2])
            hidden -= exported
            rest = [e for idx, e in enumerate(target) if idx not in matched]
            used = set(outside)
            for e in rest:
                used.update(e[2])
            if hidden & used:
                continue
            unmatched = _rebuild(rest)
            if self._select(unmatched, node.tracked) is not None:
                continue                         # the fold would leave a virtual join
            return anc, tuple(Var(theta[v.name]) for v in anc.V), unmatched
        return None


_DEF_MARK = "\x00def"


def _live_skolem(constrained, live):
    """The Skolem constraints that still matter: on a variable some atom or the
    head uses, or that such a constraint takes as argument.  The others are
    dropped now (Skolem simplification drops them at the leaves anyway): kept,
    they would make their arguments look like variables of the definition."""
    keep = {k for k in constrained if k in live}
    while True:
        more = {t.name for k in keep for t in constrained[k][1]
                if isinstance(t, Var) and t.name in constrained and t.name not in keep}
        if not more:
            return {k: constrained[k] for k in constrained if k in keep}
        keep |= more


def _merge_skolem(entries, s):
    """Apply `s` to the Skolem constraints, unifying two constraints on the
    same variable; None when they cannot hold together."""
    while True:
        out = {}
        changed = False
        for key, (fid, args) in entries:
            k = s.walk(Var(key))
            if not isinstance(k, Var):
                return None                            # a null equal to a constant
            args = tuple(s.walk(t) for t in args)
            other = out.get(k.name)
            if other is None:
                out[k.name] = (fid, args)
                continue
            if other[0] != fid or len(other[1]) != len(args):
                return None                            # range disjointness
            for x, y in zip(other[1], args):
                before = len(s.m)
                if not s.unify(x, y):
                    return None                        # injectivity
                if len(s.m) != before:
                    changed = True
        entries = list(out.items())
        if not changed:
            return {k: (f, tuple(s.walk(t) for t in a)) for k, (f, a) in entries}


def _dedupe_atoms(atoms):
    seen, out = set(), []
    for a in atoms:
        k = (a.name, tuple(_key(t) for t in a.terms))
        if k not in seen:
            seen.add(k)
            out.append(a)
    return out


def _dedupe_conds(conds):
    seen, out = set(), []
    for c in conds:
        k = repr(c)
        if k not in seen:
            seen.add(k)
            out.append(c)
    return out


# -- body isomorphisms ---------------------------------------------------------- #
#
# A clause is flattened into elements (kind key, terms, variable names) so that
# atoms, negated atoms, conditions and Skolem constraints are matched alike.

def _elements(clause):
    out = []
    for a in clause.pos:
        out.append((("+", a.name, len(a.terms)), tuple(a.terms), set(a.variables()), a))
    for a in clause.neg:
        out.append((("-", a.name, len(a.terms)), tuple(a.terms), set(a.variables()), a))
    for c in clause.conds:
        names = [c.var]
        shape = _expr_shape(c.expr, names)
        out.append((("c", c.op, shape), tuple(Var(n) for n in names), set(names), c))
    for k, (fid, args) in clause.skolem.items():
        terms = (Var(k),) + tuple(args)
        names = {t.name for t in terms if isinstance(t, Var)}
        out.append((("s", fid, len(args)), terms, names, (k, fid, args)))
    return [(e[0], e[1], e[2], e[3]) for e in out]


def _rebuild(elements):
    pos, neg, conds, skolem = [], [], [], {}
    for key, _terms, _names, obj in elements:
        kind = key[0]
        if kind == "+":
            pos.append(obj)
        elif kind == "-":
            neg.append(obj)
        elif kind == "c":
            conds.append(obj)
        else:
            k, fid, args = obj
            skolem[k] = (fid, args)
    return Clause(pos, neg, conds, skolem)


def _shape(element):
    """The kind of an element and the pattern of its terms: which positions
    hold constants and which hold the same variable.  An injective mapping
    only sends an element onto one of the same shape."""
    seen = {}
    return element[0], tuple(seen.setdefault(t.name, len(seen)) if isinstance(t, Var) else None
                             for t in element[1])


def _isomorphisms(pattern, target, budget=None):
    """Injective variable mappings sending every pattern element onto a
    distinct target element: yields (theta, matched target indices).
    `budget`, a one-item list, counts down the elements tried; past zero the
    search raises Unsupported."""
    by_key, by_shape = {}, {}
    for idx, e in enumerate(target):
        by_key.setdefault(e[0], []).append(idx)
        by_shape.setdefault(_shape(e), []).append(idx)
    order = sorted(range(len(pattern)), key=lambda i: len(by_key.get(pattern[i][0], ())))
    options = [by_shape.get(_shape(pattern[i]), ()) for i in order]
    if not all(options):
        return

    def extend(theta, inverse, p_terms, t_terms):
        if budget is not None:
            budget[0] -= 1
            if budget[0] < 0:
                raise Unsupported("folding the hu-tree takes more than %d matching steps"
                                  % MAX_MATCH_STEPS)
        added = []
        for a, b in zip(p_terms, t_terms):
            if not isinstance(a, Var):
                if not _same_const(a, b):
                    for n in added:
                        del inverse[theta.pop(n)]
                    return None
                continue
            seen = theta.get(a.name)
            if seen is None:
                if b.name in inverse:
                    for n in added:
                        del inverse[theta.pop(n)]
                    return None
                theta[a.name] = b.name
                inverse[b.name] = a.name
                added.append(a.name)
            elif seen != b.name:
                for n in added:
                    del inverse[theta.pop(n)]
                return None
        return added

    # Forward checking: once an element is placed, each element still to
    # place that shares a variable with it must keep a target it fits.  Only
    # branches without a match are cut, so the matches and their order stay
    # the same; without it, a failing search tries every arrangement of the
    # elements placed before the one that fails.
    later = [[j for j in range(k + 1, len(order)) if pattern[order[j]][2] & pattern[order[k]][2]]
             for k in range(len(order))]

    def placeable(j, theta, inverse, used):
        p_terms = pattern[order[j]][1]
        for idx in options[j]:
            if idx in used:
                continue
            for a, b in zip(p_terms, target[idx][1]):
                if not isinstance(a, Var):
                    if not _same_const(a, b):
                        break
                    continue
                seen = theta.get(a.name)
                if seen is None:
                    if b.name in inverse:
                        break
                elif seen != b.name:
                    break
            else:
                return True
        return False

    def search(k, theta, inverse, used):
        if k == len(order):
            yield dict(theta), set(used)
            return
        p_terms = pattern[order[k]][1]
        for idx in options[k]:
            if idx in used:
                continue
            added = extend(theta, inverse, p_terms, target[idx][1])
            if added is None:
                continue
            used.add(idx)
            if all(placeable(j, theta, inverse, used) for j in later[k]):
                yield from search(k + 1, theta, inverse, used)
            used.discard(idx)
            for n in added:
                del inverse[theta.pop(n)]

    yield from search(0, {}, {}, set())


# --------------------------------------------------------------------------- #
# Skolem simplification (Algorithm 6 of the report)
# --------------------------------------------------------------------------- #

def simplify_skolem(pos, neg, conds, constrained, affected, skip=()):
    """Skolem simplification of a leaf body.  Returns the body without its
    Skolem constraints, or None when the rule never fires.  Atoms in `skip`
    (definition atoms) carry no constraint of their own."""
    if constrained:
        for atom in pos:
            if atom.name in skip:
                continue
            for p, t in enumerate(atom.terms):
                if isinstance(t, Var) and t.name in constrained \
                        and (atom.name, p) not in affected:
                    return None          # a null bound to a harmless variable
        for k in constrained:
            if _reaches(k, constrained):
                return None              # f(..f(..)..): injectivity
        for atom in neg:
            if set(atom.variables()) & set(constrained):
                raise Unsupported("a null bound to a Skolem term is tested under negation")
        for cond in conds:
            if set(_cond_vars(cond)) & set(constrained):
                raise Unsupported("a null bound to a Skolem term is used in a condition")
    return pos, neg, conds


def _reaches(start, constrained):
    stack = [t.name for t in constrained[start][1] if isinstance(t, Var)]
    seen = set()
    while stack:
        v = stack.pop()
        if v == start:
            return True
        if v in seen or v not in constrained:
            continue
        seen.add(v)
        stack.extend(t.name for t in constrained[v][1] if isinstance(t, Var))
    return False


# --------------------------------------------------------------------------- #
# The rewriting
# --------------------------------------------------------------------------- #

class Rewriter:
    def __init__(self, program, info, libs, inputs=(), outputs=(), stratified=True,
                 deadline=None):
        self.program = program
        self.deadline = deadline
        self.libs = libs
        self.inputs = inputs
        self.outputs = outputs
        self.stratified = stratified
        self.alias = _dom_alias(libs)
        self.report = Report()
        taken = set(info.arity)
        for rule in program.rules:
            for a in rule.head + [l.atom for l in rule.body]:
                taken.update(a.variables())
            for c in rule.conditions:
                taken.update(_cond_vars(c))
        self.fresh = _Fresh(taken)
        self.grounded = {}           # (predicate, positions) -> grounding predicate
        self.failed = set()          # repr of rules not to try again

    def run(self, info):
        rules = list(self.program.rules)
        if any(r.kind == EGD for r in rules):
            self.report.skipped.extend(
                (_show(j.rule), "the program has EGDs, which can merge the nulls the "
                 "rewriting tells apart", _origin(j.rule)) for j in info.harmful_joins
                if j.rule.kind == TGD)
            return None
        budget = max(MIN_RULE_BUDGET, RULE_BUDGET_FACTOR * len(rules))
        original = len(rules)
        current_info = info
        changed = False
        for _pass in range(MAX_PASSES):
            _check_clock(self.deadline)
            todo = self._todo(current_info)
            if not todo:
                break
            mark = (len(self.report.replaced), len(self.report.recognised),
                    len(self.report.skipped), self.report.added_rules)
            candidate = self._pass(rules, current_info, todo)
            if len(candidate) - original > budget:
                # Every pass yields an equivalent program, so stopping after any
                # of them is sound: what is left is reported, not rewritten.
                r = self.report
                r.replaced, r.recognised = r.replaced[:mark[0]], r.recognised[:mark[1]]
                r.skipped, r.added_rules = r.skipped[:mark[2]], mark[3]
                r.skipped.extend((_show(j.rule), "the rewriting would add more than %d "
                                  "rules" % budget, _origin(j.rule)) for j in todo)
                break
            self.report.passes += 1
            rules = candidate
            changed = True
            current_info = self._analyse(rules)
        return rules if changed else None

    def _todo(self, info):
        """The harmful join rules to rewrite, one join each: the first whose
        variable can be brought to the two-atom form."""
        by_rule = {}
        for join in info.harmful_joins:
            rule = join.rule
            if rule.kind != TGD or repr(rule) in self.failed:
                continue
            by_rule.setdefault(id(rule), []).append(join)
        out = []
        for joins in by_rule.values():
            pick = joins[0]
            for join in joins:
                if sum(join.var in a.variables() for a in join.rule.positive) == 2 and \
                        not any(join.var in a.variables() for a in join.rule.head):
                    pick = join
                    break
            out.append(pick)
        return out

    def _analyse(self, rules):
        program = _shell(self.program, rules)
        return ana.analyse(program, self.libs, inputs=self.inputs,
                           outputs=self.outputs, stratified=self.stratified)

    def _pass(self, rules, info, joins):
        causes = index_causes(rules, info.affected)

        # Recognition (Algorithm 4): a harmful join rule whose body is
        # isomorphic to the body of an earlier one is not composed back on its
        # own; it reads the definition of the earlier rule, which is kept for
        # the purpose.
        normal = {}                            # id(original) -> (outer rule, join rule)
        for join in joins:
            if id(join.rule) not in normal:
                try:
                    normal[id(join.rule)] = self._normalise(join.rule, join.var)
                except Unsupported as why:
                    normal[id(join.rule)] = why
        representatives = []                   # (join rule, root node)
        follows = {}                           # id(original) -> (join rule, theta, root)
        for join in joins:
            shape = normal[id(join.rule)]
            if isinstance(shape, Unsupported) or join.rule.aggregates:
                continue
            rho = shape[1]
            root = TreeBuilder(rho, join.var, info.affected, causes, self.fresh,
                               self.deadline).root()
            hit = None
            for other, other_root in representatives:
                theta = _body_isomorphism(other_root, root.core, rho)
                if theta is not None:
                    hit = (other, theta, other_root)
                    break
            if hit is not None:
                follows[id(join.rule)] = hit
            else:
                representatives.append((rho, root))
        keep = {id(hit[0]) for hit in follows.values()}

        replacement, definition = {}, {}
        for join in joins:
            original = join.rule
            if id(original) in replacement or id(original) in follows:
                continue
            self._replace(original, normal[id(original)], join.var, info, causes,
                          keep, replacement, definition)
        for join in joins:
            original = join.rule
            hit = follows.get(id(original))
            if hit is None or id(original) in replacement:
                continue
            rho, theta, root = hit
            outer, beta = normal[id(original)]
            if id(rho) not in definition:              # rho itself was left alone
                self._replace(original, normal[id(original)], join.var, info, causes,
                              keep, replacement, definition)
                continue
            body = Clause([Atom(definition[id(rho)], [Var(theta[v.name]) for v in root.V])],
                          [], [], {})
            rule = self._rule([Atom(a.name, list(a.terms), a.line) for a in beta.head],
                              body, beta)
            replacement[id(original)] = ([outer] if outer is not None else []) + [rule]
            self.report.recognised.append((_show(original), _show(rho)))

        out = []
        for rule in rules:
            new = replacement.get(id(rule))
            if new is None:
                out.append(rule)
            else:
                out.extend(new)
                self.report.added_rules += len(new)
        return out

    def _replace(self, original, shape, var, info, causes, keep, replacement, definition):
        try:
            if isinstance(shape, Unsupported):
                raise shape
            outer, rho = shape
            new_rules, def_name = self._rewrite(rho, var, info, causes, id(rho) in keep)
        except Unsupported as why:
            self.failed.add(repr(original))
            self.report.skipped.append((_show(original), str(why), _origin(original)))
            return
        if outer is not None:
            new_rules = [outer] + new_rules
        replacement[id(original)] = new_rules
        if def_name is not None:
            definition[id(rho)] = def_name
        self.report.replaced.append((_show(original), [_show(r) for r in new_rules]))

    def _normalise(self, rho, var):
        """(outer rule or None, join rule): the two-atom form of the paper.

        CHOICE (3): how the "multiple steps" of the paper are taken.

        rho:  head :- A(..h..), B(..h..), rest        becomes
              j(v) :- A(..h..), B(..h..)               (the harmful join rule)
              head :- j(v), rest
        where v are the variables of A and B that the head or the rest use.
        """
        atoms = rho.positive
        joined = [i for i, a in enumerate(atoms) if var in a.variables()]
        if len(joined) != 2:
            raise Unsupported("the harmful variable %s joins %d atoms; only "
                              "two-atom joins are rewritten" % (var, len(joined)))
        if len(atoms) == 2 and not rho.negative and not rho.conditions:
            return None, rho
        pair = [atoms[i] for i in joined]
        rest = [a for i, a in enumerate(atoms) if i not in joined]
        outside = set()
        for a in rest + rho.negative + rho.head:
            outside.update(a.variables())
        for c in rho.conditions:
            outside.update(_cond_vars(c))
        if var in outside:
            raise Unsupported("the harmful variable %s is used outside the join" % var)
        exported = []
        for a in pair:
            for v in a.variables():
                if v in outside and v not in exported:
                    exported.append(v)
        name = self.fresh.pred("%s_hje_j" % rho.head[0].name)
        join_rule = Rule(TGD, [Atom(name, [Var(v) for v in exported], rho.line)],
                         [Literal(Atom(a.name, list(a.terms), a.line)) for a in pair],
                         [], line=rho.line, source=rho.source)
        outer_body = [Literal(Atom(name, [Var(v) for v in exported], rho.line))] + \
                     [Literal(Atom(a.name, list(a.terms), a.line)) for a in rest] + \
                     [Literal(Atom(a.name, list(a.terms), a.line), True) for a in rho.negative]
        outer = Rule(TGD, [Atom(a.name, list(a.terms), a.line) for a in rho.head],
                     outer_body, [_copy_cond(c) for c in rho.conditions],
                     line=rho.line, source=rho.source)
        self._check(outer)
        # The join rule is analysed like any other: give it what the analysis
        # of `rho` gave, which is all the tree needs (no existentials, no
        # assignments, no aggregates).
        join_rule.existential_vars = []
        join_rule.assignments = []
        join_rule.filters = []
        join_rule.aggregates = []
        return outer, join_rule

    # -- one harmful join rule ------------------------------------------------- #

    def _rewrite(self, rho, var, info, causes, keep_root=False):
        if rho.aggregates:
            raise Unsupported("the rule has aggregates")
        if any(var in a.variables() for a in rho.head):
            raise Unsupported("the harmful variable %s is also in the head" % var)
        if any(var in a.variables() for a in rho.negative):
            raise Unsupported("the harmful variable %s is used under negation" % var)
        if any(var in _cond_vars(c) for c in rho.conditions):
            raise Unsupported("the harmful variable %s is used in a condition" % var)

        builder = TreeBuilder(rho, var, info.affected, causes, self.fresh, self.deadline)
        root = builder.build(keep_root)
        affected = info.affected
        defs = {n.id: self.fresh.pred("%s_hje_d" % rho.head[0].name)
                for n in builder.nodes if n.kept}
        def_names = set(defs.values())
        emitted = []                     # (head atoms, pos, neg, conds)

        def contributions(node):
            """The clauses `node` adds to the definition of its parent, as
            (arguments of d_parent, positive atoms, negated atoms, conditions)."""
            if node.leaf:
                pos = list(node.core.pos) + list(node.rest.pos)
                if node.fold is not None:
                    anc, args, unmatched = node.fold
                    pos = [Atom(defs[anc.id], list(args))] + list(unmatched.pos) \
                        + list(node.rest.pos)
                    constrained = unmatched.skolem
                else:
                    constrained = node.core.skolem
                body = simplify_skolem(pos, node.rest.neg, node.rest.conds,
                                       constrained, affected, def_names)
                return [] if body is None else [(node.head_args,) + body]
            if node.kept:
                for child in node.children:
                    for args, pos, neg, conds in contributions(child):
                        emitted.append(([Atom(defs[node.id], list(args), rho.line)],
                                        pos, neg, conds))
                return [(node.head_args, [Atom(defs[node.id], list(node.V))] + node.rest.pos,
                         node.rest.neg, node.rest.conds)]
            out = []
            for child in node.children:
                for args, pos, neg, conds in contributions(child):
                    # Inline the definition nobody folds into: unify its
                    # arguments with the head of the child's clause.
                    s = Subst(fresh=[v.name for v in node.V])
                    if not all(s.unify(v, a) for v, a in zip(node.V, args)):
                        continue
                    if node.head_args is None:              # the root: rho's head
                        head_args = [s.atom(Atom(a.name, list(a.terms), rho.line))
                                     for a in rho.head]
                    else:
                        head_args = s.terms(node.head_args)
                    out.append((head_args,
                                [s.atom(a) for a in pos + node.rest.pos],
                                [s.atom(a) for a in neg + node.rest.neg],
                                [s.cond(c) for c in conds + node.rest.conds]))
            return out

        # -- grounding (delta1, delta3) and the root --------------------------- #
        ground_rules, _name = self._ground(rho, var)
        delta3 = ground_rules[-1]
        rho_head = [Atom(a.name, list(a.terms), rho.line) for a in rho.head]
        new_rules = list(ground_rules)
        if root.kept:
            # The definition of the root must hold every match of rho, the
            # ground ones included, for folding into it to be complete.
            delta3.head = [Atom(defs[root.id], list(root.V), rho.line)]
            new_rules.append(self._rule(rho_head, Clause(
                [Atom(defs[root.id], list(root.V))], [], [], {}), rho))
            contributions(root)
        else:
            for head, pos, neg, conds in contributions(root):
                emitted.append((head, pos, neg, conds))

        # -- the clauses of the hu-tree ---------------------------------------- #
        own_existentials = set(rho.existential_vars)
        seen = set()
        for head, pos, neg, conds in emitted:
            bound = _vars_of_atoms(pos) | {c.var for c in conds}
            loose = _vars_of_atoms(head) - bound - own_existentials
            if loose:
                # CHOICE (6).  A head variable the body does not bind would be a fresh null
                # where the original rule had a specific value: refuse rather
                # than change the meaning.
                raise Unsupported("a rewritten rule would leave %s unbound"
                                  % ", ".join(sorted(loose)))
            if len(pos) == 1 and not neg and not conds and len(head) == 1 \
                    and _same_atom(head[0], pos[0]):
                continue                                   # p :- p
            rule = self._rule(head, Clause(_dedupe_atoms(pos), _dedupe_atoms(neg),
                                           _dedupe_conds(conds), {}), rho)
            sig = _canonical(rule)
            if sig in seen:
                continue
            seen.add(sig)
            new_rules.append(rule)

        new_rules = [_pretty(rule) for rule in new_rules]
        for rule in new_rules:
            self._check(rule)
        return new_rules, defs.get(root.id)

    def _ground(self, rho, var):
        """delta1 (shared per predicate and positions) and delta3.

        CHOICE (2): as in the proof of Theorem 1 -- no renaming of the
        non-cause rules, no delta2."""
        index = next(i for i, a in enumerate(rho.positive) if var in a.variables())
        atom = rho.positive[index]
        positions = tuple(p for p, t in enumerate(atom.terms)
                          if isinstance(t, Var) and t.name == var)
        key = (atom.name, positions)
        rules = []
        name = self.grounded.get(key)
        if name is None:
            name = self.fresh.pred("%s_hje_g" % atom.name)
            self.grounded[key] = name
            generic = [Var(self.fresh.var("V")) for _ in atom.terms]
            flag = self.fresh.var("D")
            conds = [Condition(flag, "=", ECall(self.alias + "isnull",
                                                [EVar(generic[positions[0]].name)])),
                     Condition(flag, "!=", EConst(True))]
            rules.append(Rule(TGD, [Atom(name, list(generic), rho.line)],
                              [Literal(Atom(atom.name, list(generic), rho.line))],
                              conds, line=rho.line, source=rho.source))
        body = []
        k = -1
        for lit in rho.body:
            if lit.negated:
                body.append(Literal(Atom(lit.atom.name, list(lit.atom.terms), lit.atom.line), True))
                continue
            k += 1
            a = lit.atom
            body.append(Literal(Atom(name if k == index else a.name, list(a.terms), a.line)))
        rules.append(Rule(TGD, [Atom(a.name, list(a.terms), a.line) for a in rho.head],
                          body, [_copy_cond(c) for c in rho.conditions],
                          line=rho.line, source=rho.source))
        return rules, name

    def _rule(self, head, clause, rho):
        body = [Literal(a) for a in clause.pos] + [Literal(a, True) for a in clause.neg]
        return Rule(TGD, head, body, list(clause.conds), line=rho.line, source=rho.source)

    def _check(self, rule):
        """Each new rule must pass the analysis of a single rule."""
        probe = Rule(rule.kind, rule.head, rule.body,
                     [_copy_cond(c) for c in rule.conditions],
                     line=rule.line, source=rule.source)
        try:
            ana._prepare_rule(probe, self.libs, ana.Analysis())
        except StaticError as exc:
            raise Unsupported("a rewritten rule is not valid: %s" % exc)

def _body_isomorphism(root, clause, beta):
    """theta mapping the body of `root` one-to-one onto `clause` (the body of
    `beta`) such that every head variable of `beta` is an argument of the
    definition of `root`; None if there is none."""
    pattern, target = _elements(root.core), _elements(clause)
    if len(pattern) != len(target):
        return None
    needed = {v for a in beta.head for v in a.variables()} & set(clause.variables())
    for count, (theta, matched) in enumerate(_isomorphisms(pattern, target)):
        if count > MAX_ISOMORPHISMS:
            return None
        if len(matched) != len(target):
            continue
        if needed <= {theta[v.name] for v in root.V}:
            return theta
    return None


def _pretty(rule):
    """The rule with its fresh variables (`Y_12`) renamed to short names that
    are unique within the rule; the user's own names are kept."""
    order = []
    for a in rule.head + [l.atom for l in rule.body]:
        for v in a.variables():
            if v not in order:
                order.append(v)
    for c in rule.conditions:
        for v in _cond_vars(c):
            if v not in order:
                order.append(v)
    fresh = {v for v in order if "_" in v and v.rsplit("_", 1)[1].isdigit()}
    taken = set(order) - fresh
    mapping = {}
    for v in order:
        if v not in fresh:
            continue
        base = v.rsplit("_", 1)[0]
        name, n = base, 1
        while name in taken:
            n += 1
            name = "%s%d" % (base, n)
        taken.add(name)
        mapping[v] = name
    if not mapping:
        return rule
    term = lambda t: Var(mapping.get(t.name, t.name)) if isinstance(t, Var) else t  # noqa: E731
    atom = lambda a: Atom(a.name, [term(t) for t in a.terms], a.line)           # noqa: E731
    conds = [Condition(mapping.get(c.var, c.var), c.op,
                       _map_expr(c.expr, lambda n: EVar(mapping.get(n, n))))
             for c in rule.conditions]
    return Rule(rule.kind, [atom(a) for a in rule.head],
                [Literal(atom(l.atom), l.negated) for l in rule.body], conds,
                line=rule.line, source=rule.source)


def _copy_cond(c):
    return Condition(c.var, c.op, _map_expr(c.expr, EVar))


def _same_atom(a, b):
    return a.name == b.name and [_key(t) for t in a.terms] == [_key(t) for t in b.terms]


def _canonical(rule):
    names = {}

    def term(t):
        if isinstance(t, Var):
            return names.setdefault(t.name, "V%d" % len(names))
        return repr(t)
    head = ",".join("%s(%s)" % (a.name, ",".join(term(t) for t in a.terms)) for a in rule.head)
    body = ",".join(("!" if l.negated else "") + "%s(%s)" % (
        l.atom.name, ",".join(term(t) for t in l.atom.terms)) for l in rule.body)
    conds = ",".join("%s%s%s" % (term(Var(c.var)), c.op,
                                 repr(_map_expr(c.expr, lambda n: EVar(term(Var(n))))))
                     for c in rule.conditions)
    return head + ":-" + body + ";" + conds


def _origin(rule):
    """Where the user wrote the rule a rewritten rule descends from."""
    return (rule.source, rule.line)


def _show(rule):
    text = repr(rule)
    return text[:-1] if text.endswith(".") else text


def _shell(program, rules):
    from .ast import Program
    out = Program()
    out.facts = program.facts
    out.annotations = program.annotations
    out.sources = program.sources
    out.parameters = program.parameters
    for r in rules:
        out.add_rule(r)
    return out


def _dom_alias(libs):
    """A library alias for the `Dom` test that the program does not use."""
    for n in itertools.count(0):
        alias = DOM_ALIAS if n == 0 else "hje%d:" % n
        known = libs.by_alias.get(alias) or libs.by_alias.get(alias[:-1])
        if (known is None or known == DOM_LIBRARY) and alias not in libs.single \
                and alias[:-1] not in libs.single:
            return alias


def rewrite(program, info, libs, inputs=(), outputs=(), stratified=True, deadline=None):
    """Rewrite the harmful joins of `program` away.

    Returns (new program or None if nothing changed, Report).  The new program
    shares facts and annotations with `program`, plus the library annotation
    of the `Dom` test, which is also registered in `libs`.  Its rules are
    analysed once more by the caller.  Past `deadline` (time.monotonic()), it
    raises ResourceExceeded.
    """
    rewriter = Rewriter(program, info, libs, inputs, outputs, stratified, deadline)
    annotation = Annotation("library", [rewriter.alias, DOM_LIBRARY])
    libs.add(annotation)
    try:
        rules = rewriter.run(info)
    except StaticError as exc:
        # The rewritten program failed the analysis (it should not): keep the
        # original one and say so.
        rewriter.report.skipped.append(("(whole program)", "the rewriting failed "
                                        "the analysis: %s" % exc, None))
        return None, rewriter.report
    if rules is None or not rewriter.report.changed:
        return None, rewriter.report
    out = _shell(program, rules)
    out.annotations = list(program.annotations) + [annotation]
    return out, rewriter.report
