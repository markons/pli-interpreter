"""PL/I -> Python source generator (experimental).

    python -m pli.pygen prog.pli [more.pli ...] [-o prog.py] [--run]
                        [--stats] [--parm STRING]

The generated module is a normal Python program (`python prog.py`)
that imports the pli package as its runtime library (pli/pyrt.py):

* every PL/I procedure becomes a Python function; nested procedures
  become nested functions, so Python closures give PL/I's lexical
  scoping (and recursion) for free;
* DO loops (WHILE/UNTIL, TO/BY, REPEAT, single value), IF, SELECT,
  CALL, RETURN, STOP, LEAVE/ITERATE become Python control flow;
  GOTO to a label of the same statement list becomes a dispatch loop;
* variables are Python locals aliasing the interpreter's own storage
  boxes (Variable / PLIArray), so assignments, by-reference arguments,
  conversions, conditions and ON-units behave exactly as interpreted;
* expressions call the interpreter's operator/builtin code directly
  (no AST walking);
* anything else -- GET, record I/O, EXEC SQL, BEGIN blocks, ON
  statements, structures, BASED/CONTROLLED/DEFINED storage, condition
  prefixes, ... -- is executed by the interpreter from the AST node
  (a "fallback"), so the generated program runs every program the
  interpreter runs.  `--stats` reports how much was compiled.

Compiled code must reproduce the interpreter's exec_block semantics
exactly: each statement of a statement list is guarded so a condition
is dispatched to its ON-unit and execution resumes at the next
statement of that list.
"""
import os
import sys

from . import nodes as N
from .interpreter import (Interpreter, _BUILTINS, _NILADIC_BUILTINS,
                          _UNEVALUATED_BUILTINS, _is_dec_literal)
from .pyrt import number_nodes

_STORAGE_ATTRS = {"BASED", "CONTROLLED", "DEFINED", "FILE", "ENTRY",
                  "ENTRY_RETURNS", "GENERIC_ENTRY", "LIKE", "LABEL"}
_OTHER_GENERIC = {"BUILTIN", "EVENT", "TASK", "AREA", "OFFSET"}
# set by the runtime in the global environment (EXEC SQL): must stay
# dynamic lookups, never pre-declared implicit locals
_RUNTIME_GLOBALS = {"SQLCODE", "SQLSTATE", "SQLERRM"}


class GenError(Exception):
    pass


def pyname(prefix, name):
    out = []
    for ch in name:
        out.append({"$": "_D_", "#": "_H_", "@": "_A_"}.get(ch, ch))
    return prefix + "".join(out)


def unlabel(stmt):
    while isinstance(stmt, N.Labeled):
        stmt = stmt.stmt
    return stmt


def walk(x):
    """All AST nodes below (and including) x."""
    if isinstance(x, N.Node):
        yield x
        for f in x._fields:
            yield from walk(getattr(x, f))
    elif isinstance(x, (list, tuple)):
        for y in x:
            yield from walk(y)


def walk_scope(x):
    """Nodes of one procedure activation: does not descend into nested
    procedures or BEGIN blocks (separate scopes)."""
    if isinstance(x, (N.ProcDef, N.BeginBlock)):
        return
    if isinstance(x, N.Node):
        yield x
        for f in x._fields:
            yield from walk_scope(getattr(x, f))
    elif isinstance(x, (list, tuple)):
        for y in x:
            yield from walk_scope(y)


class Sym:
    def __init__(self, kind, owner, alias=False, proc=None):
        self.kind = kind          # scalar | array | proc | label | other
        self.owner = owner        # ProcInfo
        self.alias = alias        # compiled code may use a box alias
        self.proc = proc          # ProcInfo for kind == proc


class ProcInfo:
    def __init__(self, name, node, parent):
        self.name = name
        self.node = node
        self.parent = parent
        self.children = []
        self.syms = {}
        self.members = set()      # structure member names declared here
        self.compiled = True
        self.implicit = set()     # names pre-declared at entry
        self.uses = set()         # names referenced with no declaration
        self.begin_uses = set()   # ... from inside BEGIN blocks
        self.py = pyname("p_", name)
        self.env = pyname("e_", name)

    def ancestors(self):
        p = self.parent
        while p is not None:
            yield p
            p = p.parent

    def descendants(self):
        for c in self.children:
            yield c
            yield from c.descendants()


def _decl_kind(item):
    kinds = {k for k, _ in item.attrs}
    if kinds & _STORAGE_ATTRS:
        return "other"
    for k, v in item.attrs:
        if k == "GENERIC" and v[0] in _OTHER_GENERIC:
            return "other"
    if item.level is not None:
        return "other"            # structures / members: interpreter
    return "array" if item.dims is not None else "scalar"


class Analyzer:
    """Static scopes: what each name means in each procedure."""

    def __init__(self, program):
        self.top = []
        self.globals = {}
        for stmt in program:
            if isinstance(stmt, N.Labeled) and \
                    isinstance(unlabel(stmt), N.ProcDef):
                pi = self._proc(stmt.name, unlabel(stmt), None)
                self.top.append(pi)
                self.globals[stmt.name] = Sym("proc", None, proc=pi)
        # labels that some GOTO (compiled, interpreted or in an ON-unit)
        # may jump to; None in the set = GOTO through a label variable
        self.goto_targets = set()
        consts = {n.name for n in walk(program) if isinstance(n, N.Labeled)}
        for n in walk(program):
            if isinstance(n, N.Goto):
                self.goto_targets.add(n.label if n.label in consts
                                      else None)
        self.has_sql = any(isinstance(n, N.ExecSql) for n in walk(program))
        if self.has_sql:
            # EXEC SQL WHENEVER ... GOTO label: the target is inside
            # opaque SQL text, so any label may be jumped to
            self.goto_targets.add(None)
        for pi in self.top:
            self._uses(pi)
        for pi in self.top:
            self._implicit(pi)

    def _proc(self, name, node, parent):
        pi = ProcInfo(name, node, parent)
        for p in node.params:
            pi.syms[p] = Sym("other", pi)
        # prefix region: leading declarations, run before anything else
        prefix = True
        for stmt in node.body:
            inner = unlabel(stmt)
            if isinstance(stmt, N.Labeled) and isinstance(inner, N.ProcDef):
                child = self._proc(stmt.name, inner, pi)
                pi.children.append(child)
                pi.syms[stmt.name] = Sym("proc", pi, proc=child)
                continue
            if isinstance(inner, N.EntryStmt):
                pi.compiled = False
            if not isinstance(stmt, (N.Declare, N.Null)):
                prefix = False
            if isinstance(stmt, N.Declare):
                self._declare(pi, stmt, prefix)
        for n in walk_scope(node.body):
            if isinstance(n, N.Declare) and n not in node.body:
                self._declare(pi, n, False)
            if isinstance(n, N.Labeled):
                inner = unlabel(n)
                if isinstance(inner, N.ProcDef):
                    if n not in node.body:      # proc inside DO group etc.
                        pi.syms[n.name] = Sym("other", pi)
                elif isinstance(inner, (N.FormatStmt, N.EntryStmt)):
                    pi.syms[n.name] = Sym("other", pi)
                else:
                    pi.syms.setdefault(n.name, Sym("label", pi))
        if not pi.compiled:
            # interpreted procedure: its nested procedures are too
            for d in pi.descendants():
                d.compiled = False
        return pi

    def _declare(self, pi, stmt, prefix):
        for item in stmt.items:
            kind = _decl_kind(item)
            if item.level is not None and item.level > 1:
                pi.members.update(item.names)
                continue
            for name in item.names:
                pi.syms[name] = Sym(kind, pi, alias=prefix and
                                    kind in ("scalar", "array"))

    def lookup(self, pi, name):
        p = pi
        while p is not None:
            if name in p.syms:
                return p.syms[name]
            p = p.parent
        return self.globals.get(name)

    def is_member(self, pi, name):
        p = pi
        while p is not None:
            if name in p.members:
                return True
            p = p.parent
        return False

    def _ref_names(self, node):
        """Names referenced as variables (not builtins) in a scope."""
        for n in walk_scope(node):
            if isinstance(n, N.Ref):
                yield n.name, n.args is not None
            elif isinstance(n, N.DoIter):
                yield n.var, False

    def _uses(self, pi):
        for name, has_args in self._ref_names(pi.node.body):
            if self.lookup(pi, name) is None and \
                    not self.is_member(pi, name) and \
                    not has_args and name not in _NILADIC_BUILTINS:
                pi.uses.add(name)
        for n in walk(pi.node.body):
            if isinstance(n, N.BeginBlock):
                for m in walk(n.body):
                    if isinstance(m, N.Ref):
                        pi.begin_uses.add(m.name)
        for c in pi.children:
            self._uses(c)

    def _implicit(self, pi):
        related = list(pi.ancestors()) + list(pi.descendants())
        for name in pi.uses:
            if name in pi.begin_uses or name in _RUNTIME_GLOBALS or \
                    self.has_sql and name.startswith("SQL"):
                continue
            if any(name in r.uses or name in r.begin_uses for r in related):
                continue
            pi.implicit.add(name)
        for c in pi.children:
            self._implicit(c)


class Loop:
    def __init__(self, label):
        self.label = label
        self.needs_catch = False


class Gen:
    def __init__(self, program):
        self.program = program
        self.nodes = number_nodes(program)
        self.index = {id(n): i for i, n in enumerate(self.nodes)}
        self.an = Analyzer(program)
        self.lines = []
        self.ind = 1
        self.consts = {}          # python name -> init expression
        self.uniq = 0
        self.loops = []           # Loop or None (barrier)
        self.pi = None
        self.stats_compiled = 0
        self.stats_fallback = 0
        self.fallback_kinds = {}

    # -- helpers ------------------------------------------------------------

    def w(self, text):
        self.lines.append("    " * self.ind + text)

    def tmp(self, base):
        self.uniq += 1
        return "_%s%d" % (base, self.uniq)

    def idx(self, node):
        return self.index[id(node)]

    def nref(self, node):
        """Python name bound to the AST node object (for line numbers)."""
        i = self.idx(node)
        name = "n%d" % i
        self.consts[name] = "NODES[%d]" % i
        return name

    def env(self):
        return self.pi.env

    def sym(self, name):
        return self.an.lookup(self.pi, name)

    def alias_of(self, name, kinds=("scalar", "array")):
        """Python alias for a variable usable from compiled code, else
        None (-> interpreter fallback)."""
        s = self.sym(name)
        if s is None:
            if name in self.pi.implicit:
                return pyname("v_", name), "scalar"
            return None
        if s.kind in kinds and s.alias:
            return pyname("v_", name), s.kind
        return None

    # -- program --------------------------------------------------------------

    def generate(self, texts, include_dir, origin):
        body_start = len(self.lines)
        for pi in self.an.top:
            self.gen_proc(pi, top=True)
        names = ", ".join("%r: %s" % (pi.name, pi.py)
                          for pi in self.an.top if pi.compiled)
        self.w("return {%s}" % names)
        body = self.lines[body_start:]
        head = [
            "#!/usr/bin/env python3",
            "# Generated by pli.pygen from %s -- do not edit." % origin,
            "# Runtime: the pli package (pli/pyrt.py).",
            "import os",
            "import sys",
            "try:",
            "    import pli  # noqa: F401",
            "except ImportError:",
            "    sys.path.insert(0, %r)" % os.path.dirname(
                os.path.dirname(os.path.abspath(__file__))),
            "from pli.pyrt import (Environment, PLICondition, PLIError, "
            "GotoSignal, ReturnSignal,",
            "                      StopSignal, LeaveSignal, IterateSignal, "
            "BitStr, convert,",
            "                      to_number, is_true, compare, dummy_cell, main)",
            "",
            "TEXTS = %r" % (texts,),
            "INCLUDE_DIR = %r" % include_dir,
            "",
            "",
            "def program(rt):",
            "    NODES = rt.NODES",
            "    binop_value, unop_value = rt.binop_value, rt.unop_value",
            "    setv, seta, bi, need = rt.setv, rt.seta, rt.bi, rt.need",
            "    put_list_value = rt.put_list_value",
            "    dispatch_condition = rt.dispatch_condition",
        ]
        for name in sorted(self.consts, key=lambda k: (len(k), k)):
            head.append("    %s = %s" % (name, self.consts[name]))
        tail = ["", "", "if __name__ == '__main__':",
                "    sys.exit(main(TEXTS, INCLUDE_DIR, program))", ""]
        return "\n".join(head + body + tail)

    # -- procedures ---------------------------------------------------------

    def gen_proc(self, pi, top=False):
        if not pi.compiled:
            return            # registered by the interpreter as usual
        saved_pi, saved_loops = self.pi, self.loops
        self.pi, self.loops = pi, []
        node = pi.node
        parent_env = "rt.global_env" if top else saved_pi.env
        self.w("")
        self.w("def %s(cells):" % pi.py)
        self.ind += 1
        self.w("rt.arity(cells, %d, %r)" % (len(node.params), pi.name))
        self.w("%s = Environment(%s)" % (pi.env, parent_env))
        for k, p in enumerate(node.params):
            self.w("%s.declare(%r, cells[%d])" % (pi.env, p, k))
        for child in pi.children:
            self.gen_proc(child)
        compiled = ", ".join("%r: %s" % (c.name, c.py)
                             for c in pi.children if c.compiled)
        self.w("rt.hoist(%s, %s, {%s})" % (pi.env, self.nref(node), compiled))
        for name in sorted(pi.implicit):
            self.w("%s = rt.implicit(%s, %r)" % (pyname("v_", name),
                                                 pi.env, name))
        self.w("rt.enter(%r)" % pi.name)
        self.w("try:")
        self.ind += 1
        n0 = len(self.lines)
        self.gen_list(node.body)
        if len(self.lines) == n0:
            self.w("pass")
        self.ind -= 1
        self.w("except ReturnSignal as _r:")
        self.w("    return rt.retval(_r.value, %s, %s)"
               % (self.nref(node), pi.env))
        self.w("finally:")
        self.w("    rt.leave()")
        self.w("return None")
        self.ind -= 1
        self.pi, self.loops = saved_pi, saved_loops

    # -- statement lists (exec_block semantics) ---------------------------------

    def gen_list(self, stmts):
        labels = {}
        targets = self.an.goto_targets
        for i, s in enumerate(stmts):
            t = s
            while isinstance(t, (N.Labeled, N.Prefix)):
                if isinstance(t, N.Labeled):
                    labels[t.name] = i
                t = t.stmt
            if isinstance(t, N.ProcDef):
                for k in [k for k, v in labels.items() if v == i]:
                    del labels[k]
        if None not in targets:
            labels = {k: v for k, v in labels.items() if k in targets}
        if not labels:
            for s in stmts:
                self.gen_guarded(s)
            return
        pc = self.tmp("pc")
        lab = self.tmp("labels")
        self.consts[lab] = repr(labels)
        self.w("%s = 0" % pc)
        self.w("while True:")
        self.ind += 1
        self.w("try:")
        self.ind += 1
        self.loops.append(None)           # barrier: break/continue here
        for i, s in enumerate(stmts):     # would hit the dispatch loop
            self.w("if %s <= %d:" % (pc, i))
            self.ind += 1
            n0 = len(self.lines)
            self.gen_guarded(s)
            if len(self.lines) == n0:
                self.w("pass")
            self.ind -= 1
        self.loops.pop()
        self.w("break")
        self.ind -= 1
        self.w("except GotoSignal as _g:")
        self.w("    %s = %s.get(_g.label, -1)" % (pc, lab))
        self.w("    if %s < 0:" % pc)
        self.w("        raise")
        self.ind -= 1

    _UNGUARDED = ("Null", "Leave", "Iterate", "Stop", "FormatStmt",
                  "EntryStmt")

    def gen_guarded(self, stmt):
        inner = unlabel(stmt)
        if isinstance(stmt, N.Labeled) and isinstance(inner, N.ProcDef):
            return                         # hoisted at procedure entry
        if inner.kind in self._UNGUARDED or (
                isinstance(inner, N.Goto) and self._goto_const(inner)):
            self.gen_stmt(stmt)
            return
        self.w("try:")
        self.ind += 1
        n0 = len(self.lines)
        self.gen_stmt(stmt)
        if len(self.lines) == n0:
            self.w("pass")
        self.ind -= 1
        self.w("except PLICondition as _c:")
        self.w("    dispatch_condition(_c)")

    # -- statements ---------------------------------------------------------

    def fallback(self, stmt):
        self.stats_fallback += 1
        k = unlabel(stmt).kind
        self.fallback_kinds[k] = self.fallback_kinds.get(k, 0) + 1
        if any(isinstance(n, (N.Leave, N.Iterate)) for n in walk(stmt)):
            for lp in self.loops:          # conservatively: every loop
                if lp is not None:         # catches the signals
                    lp.needs_catch = True
        self.w("rt.ex(%d, %s)  # %s, line %d" % (
            self.idx(stmt), self.env(), k, stmt.lineno or
            unlabel(stmt).lineno))

    def gen_stmt(self, stmt, label=None):
        if isinstance(stmt, N.Labeled):
            inner = unlabel(stmt)
            name = stmt
            while isinstance(name, N.Labeled):
                lbl = name.name
                name = name.stmt
            if isinstance(inner, (N.DoIter, N.DoWhile)):
                method = getattr(self, "gen_" + inner.kind)
                return self._try(stmt, lambda: method(inner, lbl))
            return self.gen_stmt(inner)
        method = getattr(self, "gen_" + stmt.kind, None)
        if method is None:
            return self.fallback(stmt)
        if stmt.kind in ("DoIter", "DoWhile"):
            return self._try(stmt, lambda: method(stmt, label))
        return self._try(stmt, lambda: method(stmt))

    def _try(self, stmt, fn):
        """Generate via fn; on GenError roll back and fall back."""
        mark = len(self.lines)
        saved = (dict(self.consts), self.uniq, self.stats_compiled,
                 self.stats_fallback, dict(self.fallback_kinds))
        loops_state = [(lp, lp.needs_catch if lp else None)
                       for lp in self.loops]
        try:
            fn()
            self.stats_compiled += 1
        except GenError:
            del self.lines[mark:]
            (self.consts, self.uniq, self.stats_compiled,
             self.stats_fallback, self.fallback_kinds) = saved
            for lp, nc in loops_state:
                if lp is not None:
                    lp.needs_catch = nc
            self.fallback(stmt)

    def gen_Null(self, stmt):
        self.w("pass")

    def gen_FormatStmt(self, stmt):
        self.w("pass")

    def gen_Declare(self, stmt):
        self.w("rt.ex(%d, %s)  # DECLARE, line %d"
               % (self.idx(stmt), self.env(), stmt.lineno))
        for item in stmt.items:
            if item.level is not None and item.level > 1:
                continue
            for name in item.names:
                s = self.pi.syms.get(name)
                if s is not None and s.alias:
                    self.w("%s = %s.vars[%r]" % (pyname("v_", name),
                                                 self.env(), name))

    def gen_Assign(self, stmt):
        if getattr(stmt, "byname", False):
            raise GenError("BY NAME")
        targets = stmt.target if isinstance(stmt.target, list) \
            else [stmt.target]
        tcode = [self.target(t) for t in targets]   # validate first
        v = self.tmp("v")
        self.w("%s = %s" % (v, self.expr(stmt.value)))
        for fn in tcode:
            self.w(fn(v))

    def target(self, t):
        if not isinstance(t, N.Ref):
            raise GenError("target")
        a = self.alias_of(t.name)
        if a is None:
            raise GenError("target")
        alias, kind = a
        env = self.env()
        if kind == "scalar":
            if t.args is not None:
                raise GenError("subscripted scalar")
            return lambda v: "setv(%s, %s, %s, %r)" % (alias, v, env,
                                                         t.name)
        if t.args is None:
            return lambda v: "rt.setall(%s, %s, %s, %r)" % (alias, v, env,
                                                           t.name)
        if any(a == "*" for a in t.args):
            raise GenError("cross-section")
        subs = "[%s]" % ", ".join(self.expr(a) for a in t.args)
        return lambda v: "seta(%s, %s, %s, %s, %r)" % (alias, subs, v,
                                                         env, t.name)

    def gen_If(self, stmt):
        self.w("if is_true(%s):" % self.expr(stmt.cond))
        self.body(stmt.then)
        if stmt.els is not None:
            self.w("else:")
            self.body(stmt.els)

    def body(self, stmt):
        """A single statement in a THEN/ELSE/WHEN/OTHERWISE position
        (no own condition guard: exec_stmt, not exec_block)."""
        self.ind += 1
        n0 = len(self.lines)
        if isinstance(stmt, N.Labeled) and \
                isinstance(unlabel(stmt), N.ProcDef):
            raise GenError("procedure in IF")
        self.gen_stmt(stmt)
        if len(self.lines) == n0:
            self.w("pass")
        self.ind -= 1

    def gen_Select(self, stmt):
        subj = None
        if stmt.subject is not None:
            subj = self.tmp("s")
            self.w("%s = %s" % (subj, self.expr(stmt.subject)))
        first = True
        for exprs, body in stmt.whens:
            if subj is None:
                tests = ["is_true(%s)" % self.expr(e) for e in exprs]
            else:
                tests = ["is_true(compare('EQ', %s, %s))"
                         % (subj, self.expr(e)) for e in exprs]
            self.w("%s %s:" % ("if" if first else "elif",
                               " or ".join(tests) or "False"))
            self.body(body)
            first = False
        if stmt.otherwise is not None:
            if first:
                self.w("if True:")
            else:
                self.w("else:")
            self.body(stmt.otherwise)
        else:
            msg = "line %d: SELECT: no WHEN matched and no OTHERWISE" \
                % stmt.lineno
            if first:
                self.w("raise PLIError(%r)" % msg)
            else:
                self.w("else:")
                self.w("    raise PLIError(%r)" % msg)

    def gen_Block(self, stmt):
        if any(isinstance(unlabel(s), N.ProcDef) for s in stmt.body):
            raise GenError("procedure inside DO group")
        self.w("if True:  # DO; ... END;")
        self.ind += 1
        n0 = len(self.lines)
        self.gen_list(stmt.body)
        if len(self.lines) == n0:
            self.w("pass")
        self.ind -= 1

    # loops ---------------------------------------------------------------------

    def _loop(self, label, header, body_stmts):
        """while-loop skeleton; header() emits the per-pass tests at the
        top of the loop body (they `break` to end the loop)."""
        lp = Loop(label)
        self.w("while True:")
        self.ind += 1
        header()
        self.loops.append(lp)
        mark = len(self.lines)
        self.gen_list(body_stmts)
        if len(self.lines) == mark:
            self.w("pass")
        self.loops.pop()
        if lp.needs_catch:
            body = self.lines[mark:]
            del self.lines[mark:]
            self.w("try:")
            self.lines.extend("    " + ln for ln in body)
            lt = "_s.label is None or _s.label == %r" % label \
                if label else "_s.label is None"
            self.w("except LeaveSignal as _s:")
            self.w("    if %s:" % lt)
            self.w("        break")
            self.w("    raise")
            self.w("except IterateSignal as _s:")
            self.w("    if %s:" % lt)
            self.w("        continue")
            self.w("    raise")
        self.ind -= 1

    def _whiles(self, conds):
        ws = [e for kw, e in conds if kw == "WHILE"]
        if len(ws) == 1:
            self.w("if not is_true(%s):" % self.expr(ws[0]))
            self.w("    break")
        elif ws:
            ok = self.tmp("ok")
            self.w("%s = True" % ok)
            for e in ws:          # interpreter evaluates every WHILE
                self.w("if not is_true(%s):" % self.expr(e))
                self.w("    %s = False" % ok)
            self.w("if not %s:" % ok)
            self.w("    break")

    def _untils(self, conds, all_evaluated):
        us = [e for kw, e in conds if kw == "UNTIL"]
        if not us:
            return
        if all_evaluated and len(us) > 1:
            done = self.tmp("done")
            self.w("%s = False" % done)
            for e in us:
                self.w("if is_true(%s):" % self.expr(e))
                self.w("    %s = True" % done)
            self.w("if %s:" % done)
            self.w("    break")
        else:
            for e in us:
                self.w("if is_true(%s):" % self.expr(e))
                self.w("    break")

    def gen_DoWhile(self, stmt, label=None):
        conds = stmt.conds
        has_until = any(kw == "UNTIL" for kw, _ in conds)
        first = self.tmp("first") if has_until else None
        if first:
            self.w("%s = True" % first)

        def header():
            if first:
                self.w("if not %s:" % first)
                self.ind += 1
                self._untils(conds, all_evaluated=True)
                self.ind -= 1
                self.w("%s = False" % first)
            self._whiles(conds)
        self._loop(label, header, stmt.body)

    def gen_DoIter(self, stmt, label=None):
        if len(stmt.specs) != 1:
            raise GenError("multiple DO specifications")
        a = self.alias_of(stmt.var, kinds=("scalar",))
        if a is None:
            raise GenError("DO control variable")
        var = a[0]
        spec = stmt.specs[0]
        self.w("%s.value = convert(%s, %s.decl)"
               % (var, self.expr(spec.start), var))
        if spec.repeat is not None:
            first = self.tmp("first")
            self.w("%s = True" % first)
            env = self.env()

            def header():
                self.w("if not %s:" % first)
                self.ind += 1
                self._untils(spec.conds, all_evaluated=False)
                self.w("%s.value = rt._convert(%s, %s.decl, %s)"
                       % (var, self.expr(spec.repeat), var, env))
                self.ind -= 1
                self.w("%s = False" % first)
                self._whiles(spec.conds)
            return self._loop(label, header, stmt.body)
        if spec.to is None and spec.by is None and not spec.conds:
            # single value: body once (LEAVE/ITERATE both end it)
            lp = Loop(label)
            self.w("for _once in (0,):")
            self.ind += 1
            self.loops.append(lp)
            mark = len(self.lines)
            self.gen_list(stmt.body)
            if len(self.lines) == mark:
                self.w("pass")
            self.loops.pop()
            if lp.needs_catch:
                body = self.lines[mark:]
                del self.lines[mark:]
                self.w("try:")
                self.lines.extend("    " + ln for ln in body)
                lt = "_s.label is None or _s.label == %r" % label \
                    if label else "_s.label is None"
                self.w("except (LeaveSignal, IterateSignal) as _s:")
                self.w("    if not (%s):" % lt)
                self.w("        raise")
            self.ind -= 1
            return
        by = self.tmp("by")
        first = self.tmp("first")
        self.w("%s = %s" % (by, "to_number(%s)" % self.expr(spec.by)
                            if spec.by is not None else "1"))
        self.w("%s = True" % first)

        def header():
            self.w("if not %s:" % first)
            self.ind += 1
            self._untils(spec.conds, all_evaluated=False)
            self.w("%s.value = convert(to_number(%s.value) + %s, %s.decl)"
                   % (var, var, by, var))
            self.ind -= 1
            self.w("%s = False" % first)
            if spec.to is not None:
                lim, cur = self.tmp("lim"), self.tmp("cur")
                self.w("%s = to_number(%s)" % (lim, self.expr(spec.to)))
                self.w("%s = to_number(%s.value)" % (cur, var))
                self.w("if (%s >= 0 and %s > %s) or (%s < 0 and %s < %s):"
                       % (by, cur, lim, by, cur, lim))
                self.w("    break")
            self._whiles(spec.conds)
        self._loop(label, header, stmt.body)

    def _jump(self, stmt, sig, word):
        target = None
        for lp in reversed(self.loops):
            if lp is None:
                target = "barrier"
                break
            if stmt.label is None or lp.label == stmt.label:
                target = lp
                break
        if isinstance(target, Loop) and target is self.loops[-1]:
            self.w(word)
            return
        if isinstance(target, Loop):
            target.needs_catch = True
        else:
            for lp in self.loops:
                if lp is not None:
                    lp.needs_catch = True
        self.w("raise %s(%r)" % (sig, stmt.label))

    def gen_Leave(self, stmt):
        self._jump(stmt, "LeaveSignal", "break")

    def gen_Iterate(self, stmt):
        self._jump(stmt, "IterateSignal", "continue")

    def _goto_const(self, stmt):
        s = self.sym(stmt.label)
        return s is not None and s.kind == "label"

    def gen_Goto(self, stmt):
        if not self._goto_const(stmt):
            raise GenError("GOTO label variable")
        self.w("raise GotoSignal(%r)" % stmt.label)

    def gen_Stop(self, stmt):
        self.w("raise StopSignal()")

    def gen_Return(self, stmt):
        if stmt.value is None:
            self.w("return None")
        else:
            self.w("return rt.retval(%s, %s, %s)" % (
                self.expr(stmt.value), self.nref(self.pi.node), self.env()))

    def gen_CallStmt(self, stmt):
        if stmt.opts or stmt.name == "PLITDLI":
            raise GenError("CALL options")
        s = self.sym(stmt.name)
        if s is None or s.kind != "proc" or not s.proc.compiled:
            raise GenError("CALL target")
        self.w("%s([%s])" % (s.proc.py, ", ".join(
            self.arg(a) for a in stmt.args)))

    def gen_Put(self, stmt):
        for c in stmt.clauses:
            if c[0] not in ("PAGE", "SKIP", "LIST", "EDIT"):
                raise GenError("PUT %s" % c[0])
        n_items = sum(len(c[1]) for c in stmt.clauses
                      if c[0] in ("LIST", "EDIT") and c[1])
        lines = []
        wflag = None
        for k, c in enumerate(stmt.clauses):
            if c[0] == "PAGE":
                lines.append("rt.put_page()")
            elif c[0] == "SKIP":
                lines.append("rt.put_skip(%s)" % (
                    self.expr(c[1]) if c[1] is not None else "1"))
            elif c[0] == "LIST":
                if wflag is None:
                    wflag = self.tmp("w")
                for e in c[1]:
                    lines.append("%s = put_list_value(%s, %s)"
                                 % (wflag, self.expr(e), wflag))
            elif c[0] == "EDIT":
                lines.append("rt.put_edit([%s], %s, %d, %s)" % (
                    ", ".join(self.expr(e) for e in c[1]),
                    self.idx(stmt), k, self.env()))
        if wflag is not None:
            lines.insert(0, "%s = False" % wflag)
        if n_items:
            self.w("try:")
            for ln in lines:
                self.w("    " + ln)
            self.w("finally:")
            self.w("    rt.last_count = %d" % n_items)
        else:
            for ln in lines:
                self.w(ln)

    # -- expressions --------------------------------------------------------------

    def arg(self, a):
        """Argument cell: by reference for a plain variable, else a
        dummy (mirrors Interpreter._arg_cell)."""
        if a == "*":
            raise GenError("'*' argument")
        if isinstance(a, N.Ref) and a.args is None:
            al = self.alias_of(a.name)
            if al is not None:
                return al[0]
            s = self.sym(a.name)
            if s is None or s.kind != "proc":
                return "rt.argcell(%d, %s)" % (self.idx(a), self.env())
        if isinstance(a, N.Member) and a.args is None:
            return "rt.argcell(%d, %s)" % (self.idx(a), self.env())
        return "dummy_cell(%s, %r)" % (self.expr(a), _is_dec_literal(a))

    def fb_expr(self, node):
        return "rt.ev(%d, %s)" % (self.idx(node), self.env())

    def expr(self, node):
        method = getattr(self, "expr_" + node.kind, None)
        if method is None:
            return self.fb_expr(node)
        return method(node)

    def expr_Num(self, node):
        v = node.value
        if isinstance(v, bool) or not isinstance(v, int):
            name = "k%d" % self.idx(node)
            self.consts[name] = "NODES[%d].value" % self.idx(node)
            return name
        return repr(v)

    def expr_Str(self, node):
        return repr(node.value)

    def expr_Bits(self, node):
        name = "k%d" % self.idx(node)
        self.consts[name] = "BitStr(NODES[%d].value)" % self.idx(node)
        return name

    def expr_BinOp(self, node):
        return "binop_value(%r, %s, %s, %s)" % (
            node.op, self.expr(node.left), self.expr(node.right),
            self.nref(node))

    def expr_UnOp(self, node):
        return "unop_value(%r, %s)" % (node.op, self.expr(node.operand))

    def expr_Ref(self, node):
        name = node.name
        s = self.sym(name)
        if s is None and name not in self.pi.implicit:
            if self.an.is_member(self.pi, name):
                return self.fb_expr(node)
            if node.args is not None or name in _NILADIC_BUILTINS:
                return self.builtin(node)
            return self.fb_expr(node)          # implicit, dynamic
        if s is not None and s.kind == "proc":
            if not s.proc.compiled:
                return self.fb_expr(node)
            return "need(%s([%s]), %r)" % (
                s.proc.py, ", ".join(self.arg(a) for a in node.args or []),
                name)
        a = self.alias_of(name)
        if a is None:
            return self.fb_expr(node)
        alias, kind = a
        if kind == "scalar":
            if node.args is not None:
                return self.fb_expr(node)
            return "%s.value" % alias
        if node.args is None:
            return alias                        # whole array
        if any(x == "*" for x in node.args):
            return self.fb_expr(node)
        return "%s.get([%s])" % (alias, ", ".join(self.expr(x)
                                                  for x in node.args))

    def builtin(self, node):
        name = node.name
        if name not in _BUILTINS and name not in _NILADIC_BUILTINS:
            return self.fb_expr(node)
        if name in _UNEVALUATED_BUILTINS or any(
                x == "*" for x in node.args or []):
            return self.fb_expr(node)
        return "bi(%r, [%s], %d, %s)" % (
            name, ", ".join(self.expr(x) for x in node.args or []),
            self.idx(node), self.env())


def generate(paths, origin=None):
    """Preprocess + parse the source files and return (python_source,
    gen) -- gen carries the compiled/fallback statistics."""
    interp = Interpreter()
    texts = []
    include_dir = "."
    for k, path in enumerate(paths):
        with open(path, "r", encoding="utf-8-sig") as f:
            src = f.read()
        incdir = os.path.dirname(os.path.abspath(path))
        if k == 0:
            include_dir = incdir
        texts.append(interp.expand_source(src, incdir))
    program = []
    for t in texts:
        program.extend(interp.parse_expanded(t))
    gen = Gen(program)
    origin = origin or ", ".join(os.path.basename(p) for p in paths)
    return gen.generate(texts, include_dir, origin), gen


def main(argv):
    import argparse
    import subprocess
    ap = argparse.ArgumentParser(prog="python -m pli.pygen",
                                 description="PL/I -> Python generator")
    ap.add_argument("files", nargs="+")
    ap.add_argument("-o", "--output")
    ap.add_argument("--run", action="store_true",
                    help="run the generated program afterwards")
    ap.add_argument("--stats", action="store_true",
                    help="report compiled vs interpreter-fallback statements")
    ap.add_argument("--parm", default=None)
    args = ap.parse_args(argv)
    from .parser import ParseError
    from .lexer import LexError
    from .interpreter import PLIError
    try:
        code, gen = generate(args.files)
    except (PLIError, ParseError, LexError) as e:
        print("PL/I error: %s" % e, file=sys.stderr)
        return 1
    out = args.output or os.path.splitext(args.files[0])[0] + ".py"
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        f.write(code)
    if args.stats:
        total = gen.stats_compiled + gen.stats_fallback
        pct = 100.0 * gen.stats_compiled / total if total else 100.0
        kinds = ", ".join("%s %d" % kv for kv in
                          sorted(gen.fallback_kinds.items()))
        print("%s: %d statements compiled, %d via interpreter (%.0f%% "
              "compiled)%s" % (out, gen.stats_compiled, gen.stats_fallback,
                               pct, "; fallback: " + kinds if kinds else ""),
              file=sys.stderr)
    if args.run:
        cmd = [sys.executable, out]
        if args.parm is not None:
            cmd += ["--parm", args.parm]
        return subprocess.call(cmd)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
