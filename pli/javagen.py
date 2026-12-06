"""PL/I -> Java transpiler (experimental, structured F-level subset).

Scope: external and nested/recursive procedures, FIXED BINARY (as Java
long) / FLOAT (as double) / CHAR / BIT / COMPLEX scalars, arrays of any
dimensionality with arbitrary bounds (row-major, bounds-checked) and
aggregate whole-array assignment, structures (DCL 1/2/.../LIKE, nested
structures, qualified/partially-qualified/unqualified member access,
structure assignment, structure/structure-member CALL arguments,
PUT LIST/PUT DATA leaf flattening -- see StructType/_resolve_struct_node
below), IF/DO(WHILE|UNTIL|iterative)/SELECT, GOTO restricted to labels
at a procedure's own top level (goto-elimination via a switch/while
dispatch loop), LEAVE/ITERATE via labeled break/continue, CALL/RETURN,
multitasking (CALL...EVENT(e), WAIT, COMPLETION, STATUS via real Java
threads), PUT/GET LIST, PUT/GET DATA (explicit ref list only), PUT/GET
STRING, PUT EDIT (A,F,X,COL) + FORMAT statements + R(label) + (n)FMT
repetition, string/bit/arithmetic/complex builtins.

Deliberately NOT supported (raises CodegenError with a clear message
rather than silently mistranslating): arrays of structures, BASED/
CONTROLLED structures, REFER, structure aggregate expressions, BY NAME
assignment, PICTURE, ON-conditions, BASED/POINTER/CONTROLLED/DEFINED/
UNSPEC, record I/O, exact FIXED DECIMAL, BEGIN blocks, GET EDIT, file
I/O, SQL. The preprocessor is fine (it already runs as a text pass
before parsing).

Scalars are generated as 1-element Java arrays (long[1]/double[1]/
String[1]/PLI.Complex[1]/PLI.Event[1]) so CALL-by-reference is just
array aliasing; PL/I arrays map to one flat Java array regardless of
dimensionality (row-major linearization); structures map to a generated
static nested class per distinct SHAPE (not per declaration site, so a
structure parameter re-declared in a callee shares the caller's class
instead of an incompatible new one -- see _struct_signature). Nested
PL/I procedures become non-static Java inner classes, relying on
Java's automatic implicit-outer-instance capture to reproduce PL/I's
static (lexical) scoping and to make recursive self-calls and sibling
calls "just work" with no special casing at the call site; the
codegen's own symbol table (Ctx) is parent-chained the same way, so a
nested procedure's code can resolve a name declared in an enclosing
procedure.
"""
from . import nodes as N
from .fixeddec import FixedDec


class CodegenError(Exception):
    pass


# ---- small text helpers ----------------------------------------------------

def sanitize(name):
    return name.replace("#", "_H_").replace("@", "_A_")


def java_string_literal(s):
    out = ['"']
    for ch in s:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def unlabel(stmt):
    while isinstance(stmt, N.Labeled):
        stmt = stmt.stmt
    return stmt


def const_int(node, what):
    if isinstance(node, N.Num) and isinstance(node.value, int):
        return node.value
    raise CodegenError("%s must be a constant integer literal for the "
                       "Java backend" % what)


_JAVA_ELEM = {"long": "long", "double": "double", "string": "String",
             "complex": "PLI.Complex", "event": "PLI.Event"}


class StructType:
    """Java class descriptor for one PL/I structure declaration (one per
    DCL 1 .../LIKE occurrence -- not shared/interned, mirroring how the
    interpreter builds a fresh PLIStructure per declaration)."""
    def __init__(self, java_class_name):
        self.java_class_name = java_class_name
        self.members = {}    # name -> VarInfo (leaf) or StructType (nested)
        self.order = []      # member names, declaration order (for PUT LIST etc.)
        self.spec = None     # (level, subitems AST) -- kept for LIKE, mirrors
                             # the interpreter's PLIStructure.spec


class VarInfo:
    __slots__ = ("kind", "is_array", "size", "char_len", "is_bit", "varying",
                "dims", "struct_type", "file_indexed")

    def __init__(self, kind, is_array=False, size=None, char_len=None,
                is_bit=False, varying=False, dims=None, struct_type=None,
                file_indexed=False):
        self.kind = kind          # 'long'|'double'|'string'|'complex'|'event'
                                  # |'struct'|'file'
        self.is_array = is_array
        self.size = size          # total flat element count (concrete arrays)
        self.char_len = char_len  # constant CHAR(n) width, or None/"*"
        self.is_bit = is_bit
        self.varying = varying
        self.dims = dims          # [(lo,hi), ...] ints; None = scalar, or
                                  # a 1-D assumed-size (*) array parameter
        self.struct_type = struct_type  # StructType, for kind == "struct"
        self.file_indexed = file_indexed  # for kind == "file"

    def jtype(self):
        if self.kind == "struct":
            # A structure is already a Java reference type (an object):
            # no 1-element-array boxing needed for CALL-by-reference.
            return self.struct_type.java_class_name
        if self.kind == "file":
            return "PLI.PLIFile"  # plain object reference, like a struct
        # Every other field is a Java array (single bracket level): PL/I
        # scalars are 1-element arrays (so CALL-by-reference is just
        # aliasing); PL/I arrays are already reference types and need no
        # extra boxing. Multi-dimensional PL/I arrays are still ONE Java
        # array, flattened row-major (see JavaCodeGen._flat_offset).
        return _JAVA_ELEM[self.kind] + "[]"


def resolve_attrs(attrs, name=None):
    """attrs: list of (kind, value) tuples from DeclItem/proc RETURNS."""
    base = None
    char_len = None
    is_bit = False
    varying = False
    for kind, val in attrs:
        if kind in ("FIXED", "BINKW"):
            base = "long"
        elif kind in ("FLOAT", "DECKW"):
            if base != "long":
                base = "double"
        elif kind == "CHARKW":
            base = "string"
            char_len = val
        elif kind == "BIT":
            base = "string"
            is_bit = True
            char_len = val
        elif kind == "VARYING":
            varying = True
        elif kind == "INIT":
            pass
        elif kind in ("STATIC", "AUTOMATIC"):
            pass
        elif kind == "LABEL":
            raise CodegenError("LABEL variables are not supported by the "
                               "Java backend")
        elif kind == "GENERIC" and val[0] == "COMPLEX":
            base = "complex"
        elif kind == "GENERIC" and val[0] == "EVENT":
            base = "event"
        elif kind == "GENERIC":
            raise CodegenError("attribute %r is not supported by the Java "
                               "backend" % (val[0],))
        else:
            raise CodegenError("attribute %s is not supported by the Java "
                               "backend" % kind)
    # FIXED/FLOAT precision with fractional digits needs exact decimal,
    # which v1 does not implement; only checked when it matters (FIXED).
    for kind, val in attrs:
        if kind == "FIXED" and val and val[1]:
            raise CodegenError("FIXED DECIMAL(p,q) with q>0 needs exact "
                               "decimal arithmetic, not supported by the "
                               "Java backend v1")
    if base is None:
        base = "long" if (name and name[0] in "IJKLMN") else "double"
    return base, char_len, is_bit, varying


def resolve_char_len(char_len):
    """CHAR(n)/BIT(n) length -> constant int, or None for '*'/absent."""
    if char_len is None or char_len == "*":
        return None
    return const_int(char_len, "CHAR/BIT length")


def expand_init(items):
    """Mirror interpreter._expand_init: each item is ('VAL', expr) or
    ('REP', count, expr); REP's count must be a constant int in v1."""
    out = []
    for it in items:
        if isinstance(it, tuple) and it[0] == "REP":
            n = const_int(it[1], "INIT repeat count")
            out.extend([it[2]] * max(n, 0))
        elif isinstance(it, tuple) and it[0] == "VAL":
            out.append(it[1])
        else:
            out.append(it)  # legacy: bare expression node
    return out


def group_declares(items):
    """Group a flat DeclItem list into ('SCALAR', item) and
    ('STRUCT', root_item, subitems) entries, mirroring exec_Declare's
    level-based grouping (structures never span DCL statements, so
    grouping the whole concatenated multi-statement list is equivalent
    to grouping each statement separately)."""
    out = []
    i = 0
    while i < len(items):
        item = items[i]
        if item.level is None:
            out.append(("SCALAR", item))
            i += 1
        elif item.level == 1:
            j = i + 1
            while j < len(items) and (items[j].level or 0) > 1:
                j += 1
            out.append(("STRUCT", item, items[i + 1:j]))
            i = j
        else:
            raise CodegenError("line %d: level %d item %s without a "
                               "level 1" % (item.lineno, item.level,
                                           item.names[0]))
    return out


def collect_declares(body):
    out = []
    for stmt in body:
        inner = unlabel(stmt)
        if isinstance(inner, N.ProcDef):
            continue
        if isinstance(inner, N.Declare):
            out.extend(inner.items)
        elif isinstance(inner, N.Prefix):
            out.extend(collect_declares([inner.stmt]))
    return out


def always_returns(stmt):
    """Conservative static check: does this statement provably never fall
    through? Used to decide whether the trailing safety net in invoke()
    would be unreachable (a javac error, not just dead code)."""
    inner = unlabel(stmt)
    if isinstance(inner, (N.Return, N.Stop)):
        return True
    if isinstance(inner, N.If):
        return (inner.els is not None and always_returns(inner.then)
                and always_returns(inner.els))
    if isinstance(inner, N.Block):
        real = [s for s in inner.body
                if not isinstance(unlabel(s), (N.Declare, N.ProcDef, N.Null))]
        return bool(real) and always_returns(real[-1])
    if isinstance(inner, N.Select):
        if inner.otherwise is None:
            return False
        return (all(always_returns(body) for _, body in inner.whens)
                and always_returns(inner.otherwise))
    return False


def body_always_returns(body):
    real = [s for s in body
           if not isinstance(unlabel(s), (N.Declare, N.ProcDef, N.Null))]
    return bool(real) and always_returns(real[-1])


def collect_nested_procs(body):
    out = []
    for stmt in body:
        if isinstance(stmt, N.Labeled) and isinstance(stmt.stmt, N.ProcDef):
            out.append((stmt.name, stmt.stmt))
    return out


def collect_formats(body):
    out = {}
    for stmt in body:
        if isinstance(stmt, N.Labeled) and isinstance(stmt.stmt, N.FormatStmt):
            out[stmt.name] = stmt.stmt.items
    return out


class Ctx:
    """Per-procedure codegen state, chained to the lexically enclosing
    procedure's Ctx (mirrors PL/I scoping; the generated Java field
    references need no special qualification since Java's own implicit
    outer-instance capture resolves them -- this chain only needs to
    answer "is NAME known, and what VarInfo does it have")."""
    def __init__(self, syms, top_labels, dispatch_label, format_defs=None,
                parent=None):
        self.syms = syms                  # name -> VarInfo
        self.top_labels = top_labels      # name -> case index, or {}
        self.dispatch_label = dispatch_label
        self.loop_stack = []              # list of (pli_label_or_None, java_label)
        self.format_defs = format_defs or {}  # FORMAT label -> FormatItem list
        self.parent = parent

    def lookup(self, name):
        c = self
        while c is not None:
            if name in c.syms:
                return c.syms[name]
            c = c.parent
        return None


class JavaCodeGen:
    def __init__(self):
        self.lines = []
        self.indent = 0
        self.ctx = None
        self.loop_counter = 0
        self.tmp_counter = 0
        self.struct_counter = 0
        self.struct_defs = []  # generated structure-type class text, all
                               # spliced in near the top of the file
        self.struct_cache = {}  # shape signature -> StructType, so two
                                # structurally-identical DCLs (e.g. a
                                # structure parameter re-declared in the
                                # callee, matching the caller's variable)
                                # share ONE Java class instead of two
                                # incompatible ones
        self.proc_seen = {}    # id(ProcDef) -> java class name, to dedupe

    def _new_temp(self):
        self.tmp_counter += 1
        return "_tmp%d" % self.tmp_counter

    # ---- line emission ----

    def w(self, text=""):
        self.lines.append(("    " * self.indent) + text if text else "")

    # ---- top-level entry ----

    def generate(self, ast, class_name):
        top_procs = []
        for stmt in ast:
            inner = unlabel(stmt)
            if isinstance(stmt, N.Labeled) and isinstance(inner, N.ProcDef):
                top_procs.append((stmt.name, inner))
            elif isinstance(inner, N.Null):
                continue
            else:
                raise CodegenError("line %d: only PROCEDURE definitions are "
                                   "allowed at top level for the Java "
                                   "backend" % getattr(stmt, "lineno", 0))
        if not top_procs:
            raise CodegenError("no PROCEDURE found")

        main_name = None
        for name, proc in top_procs:
            if "MAIN" in [o.upper() for o in proc.options]:
                main_name = name
        if main_name is None:
            if len(top_procs) == 1:
                main_name = top_procs[0][0]
            else:
                raise CodegenError(
                    "multiple top-level procedures and none has "
                    "OPTIONS(MAIN); add OPTIONS(MAIN) to the entry point")
        main_proc = next(proc for name, proc in top_procs if name == main_name)
        if main_proc.params:
            raise CodegenError(
                "line %d: %s: OPTIONS(MAIN) with a runtime PARM parameter "
                "is not supported by the Java backend (main() is emitted "
                "with no arguments) -- drop the parameter" %
                (main_proc.lineno, main_name))

        self.ret_kinds = {}
        for name, proc in top_procs:
            self._collect_ret_kinds(name, proc)

        self.lines = []  # no package; PLI.java compiles alongside, default pkg
        self.w("public final class %s {" % class_name)
        self.indent += 1
        self.w("public static void main(String[] args) {")
        self.indent += 1
        self.w("try {")
        self.indent += 1
        self.w("new %s().invoke();" % sanitize(main_name))
        self.indent -= 1
        self.w("} finally {")
        self.indent += 1
        self.w("PLI.flushLine();")
        self.indent -= 1
        self.w("}")
        self.indent -= 1
        self.w("}")
        self.w()
        # Structure-type classes are generated as a side effect of
        # gen_proc_class (into self.struct_defs, since they may be
        # discovered mid-procedure); splice them in here, right after
        # main() and before the procedure classes, once they're all known.
        insert_at = len(self.lines)
        for name, proc in top_procs:
            self.gen_proc_class(name, proc, is_static=True)
        self.indent -= 1
        self.w("}")
        if self.struct_defs:
            self.lines[insert_at:insert_at] = self.struct_defs
        return "\n".join(self.lines) + "\n"

    def _collect_ret_kinds(self, name, proc):
        """Pre-scan every procedure (top-level and nested) for its return
        kind, so a CALL used as an expression elsewhere knows the right
        Java type before that procedure's own class is generated."""
        if proc.returns:
            ret_kind, _, _, _ = resolve_attrs(proc.returns)
        else:
            ret_kind = None
        self.ret_kinds[name] = ret_kind
        for nname, nproc in collect_nested_procs(proc.body):
            self._collect_ret_kinds(nname, nproc)

    # ---- one procedure -> one (possibly nested) class ----

    def gen_proc_class(self, pli_name, proc, is_static):
        jname = sanitize(pli_name)
        declares = collect_declares(proc.body)
        groups = group_declares(declares)
        nested = collect_nested_procs(proc.body)
        param_names = set(proc.params)

        # Process every DECLARE group (scalar/array and structure) in
        # declaration order, so a LIKE can reference an earlier structure
        # declared locally in this same procedure. local_groups collects
        # the (name, info) pairs that are NOT parameters, for field
        # emission below; param_infos is filled separately afterwards,
        # in proc.params order (which is the actual calling convention
        # and need not match declaration order).
        syms = {}
        local_scalar_items = []   # DeclItem, emitted once via _emit_field
        local_struct_roots = []   # (name, info), one default-constructed field
        for group in groups:
            if group[0] == "SCALAR":
                item = group[1]
                info = self._var_info(item)
                for nm in item.names:
                    syms[nm] = info
                # matches the pre-structures behavior: a factored DCL with
                # a mix of parameter and non-parameter names drops the
                # non-parameter ones if ANY name in the item is a
                # parameter (a narrow, pre-existing limitation, not new)
                if not any(nm in param_names for nm in item.names):
                    local_scalar_items.append(item)
            else:
                _, root_item, subitems = group
                nm = root_item.names[0]
                info = self._declare_struct(root_item, subitems, syms)
                syms[nm] = info
                if nm not in param_names:
                    local_struct_roots.append((nm, info))

        param_infos = []
        for pname in proc.params:
            if pname not in syms:
                raise CodegenError("parameter %s of %s has no DECLARE "
                                   "(required by the Java backend)"
                                   % (pname, pli_name))
            param_infos.append((pname, syms[pname]))

        ret_kind = None
        if proc.returns:
            ret_kind, _, ret_bit, _ = resolve_attrs(proc.returns)

        mods = "static final" if is_static else "final"
        self.w("%s class %s {" % (mods, jname))
        self.indent += 1

        # fields: parameters (declared, bound in invoke()) then locals
        for pname, info in param_infos:
            self.w("private %s %s;" % (info.jtype(), sanitize(pname)))
        for item in local_scalar_items:
            self._emit_field(item, syms)
        for nm, info in local_struct_roots:
            self.w("private %s %s = new %s();"
                  % (info.jtype(), sanitize(nm), info.jtype()))
        if param_infos or local_scalar_items or local_struct_roots:
            self.w()

        # This procedure's Ctx is set up now (chained to the enclosing
        # one) BEFORE generating nested procedure classes below, so a
        # nested procedure can resolve names declared in THIS procedure
        # (e.g. a shared accumulator) -- Java's own implicit
        # outer-instance capture makes the generated field references
        # work with no qualification needed, this chain only has to
        # answer "is NAME known, and what VarInfo does it have".
        old_ctx = self.ctx
        self.loop_counter += 1
        dispatch_label = "dispatch%d" % self.loop_counter
        self.ctx = Ctx(syms, {}, dispatch_label, collect_formats(proc.body),
                       parent=old_ctx)
        self.ctx.ret_kind = ret_kind

        # nested procedures declared in this body
        for nname, nproc in nested:
            self.gen_proc_class(nname, nproc, is_static=False)

        # invoke()
        jret = {"long": "long", "double": "double", "string": "String",
               None: "void"}[ret_kind]
        params_sig = ", ".join(
            "%s p_%s" % (syms[p].jtype(), sanitize(p)) for p, _ in param_infos)
        self.w("%s invoke(%s) {" % (jret, params_sig))
        self.indent += 1
        for pname, _ in param_infos:
            self.w("this.%s = p_%s;" % (sanitize(pname), sanitize(pname)))

        self._gen_proc_body(proc.body)

        # The dispatch (GOTO) loop always has a reachable `break;` after its
        # switch, so the trailing safety net stays genuinely reachable and
        # must be kept; only the label-free straight-line case can prove
        # (conservatively) that control never falls through, in which case
        # javac itself would flag the safety net as dead code.
        segs = self._flatten_segments(proc.body)
        has_dispatch = any(lbl is not None for lbl, _ in segs)
        skip_throw = (not has_dispatch) and body_always_returns(proc.body)
        if jret != "void" and not skip_throw:
            self.w('throw new RuntimeException("%s: fell off end without '
                   'RETURN");' % jname)
        self.indent -= 1
        self.w("}")
        self.indent -= 1
        self.w("}")
        self.w()
        self.ctx = old_ctx

    def _var_info(self, item):
        if any(k == "FILE" for k, _ in item.attrs):
            return self._var_info_file(item)
        base, char_len, is_bit, varying = resolve_attrs(item.attrs, item.names[0])
        if item.dims is not None:
            if len(item.dims) == 1 and item.dims[0] == ("*",):
                return VarInfo(base, is_array=True)  # 1-D assumed-size param
            if any(b == ("*",) for b in item.dims):
                raise CodegenError("assumed-size '*' bounds are only "
                                   "supported for a 1-D array parameter, "
                                   "not within a multi-dimensional array")
            dims = []
            for b in item.dims:
                lo_expr, hi_expr = b
                lo = const_int(lo_expr, "array lower bound") \
                    if lo_expr is not None else 1
                hi = const_int(hi_expr, "array upper bound")
                dims.append((lo, hi))
            size = 1
            for lo, hi in dims:
                size *= max(hi - lo + 1, 0)
            return VarInfo(base, is_array=True, size=size, dims=dims)
        cl = resolve_char_len(char_len)
        return VarInfo(base, char_len=cl, is_bit=is_bit, varying=varying)

    def _var_info_file(self, item):
        """DCL f FILE RECORD [KEYED] ENV(INDEXED); -- record I/O only
        (STREAM/PRINT files need no DCL at all, since PUT/GET LIST/EDIT
        already target stdin/stdout directly; EXCLUSIVE/REGIONAL are
        out of scope for the Java backend)."""
        indexed = False
        for k, v in item.attrs:
            if k != "GENERIC":
                continue
            gname, gargs = v
            if gname in ("ENVIRONMENT", "ENV") and gargs:
                for a in gargs:
                    n = getattr(a, "name", None)
                    if n == "INDEXED":
                        indexed = True
                    elif n == "REGIONAL":
                        raise CodegenError(
                            "line %d: ENV(REGIONAL(...)) files are not "
                            "supported by the Java backend" % item.lineno)
            elif gname == "EXCLUSIVE":
                raise CodegenError("line %d: EXCLUSIVE files are not "
                                   "supported by the Java backend"
                                   % item.lineno)
            elif gname in ("STREAM", "PRINT"):
                raise CodegenError(
                    "line %d: STREAM/PRINT file declarations are not "
                    "needed by the Java backend (PUT/GET LIST/EDIT "
                    "already target stdin/stdout directly)" % item.lineno)
        return VarInfo("file", file_indexed=indexed)

    # ---- structures ---------------------------------------------------------

    def _declare_struct(self, root_item, subitems, syms_so_far):
        """Entry point for one top-level `1 NAME, 2 ..., ...;` group ->
        VarInfo(kind='struct')."""
        lineno = root_item.lineno
        kinds = {k for k, _ in root_item.attrs}
        if "BASED" in kinds or "CONTROLLED" in kinds:
            raise CodegenError("line %d: BASED/CONTROLLED structures are "
                               "not yet supported by the Java backend"
                               % lineno)
        if root_item.dims is not None:
            raise CodegenError("line %d: arrays of structures are not "
                               "supported by the Java backend" % lineno)
        like_ref = next((v for k, v in root_item.attrs if k == "LIKE"), None)
        if like_ref is not None:
            tmpl = self._resolve_like_target(like_ref, syms_so_far, lineno)
            level, subitems = tmpl.spec
        else:
            level = root_item.level
        stype = self._new_struct_type(subitems, level)
        return VarInfo("struct", struct_type=stype)

    def _new_struct_type(self, subitems, level):
        """Build one StructType (recursively, for nested members) and
        append its generated Java class text to self.struct_defs, using
        a temporarily redirected line buffer so the class body can be
        built with the normal indent-aware self.w(). Reuses an existing
        class for a structurally-identical shape (see struct_cache)."""
        sig = self._struct_signature(subitems, level)
        cached = self.struct_cache.get(sig)
        if cached is not None:
            return cached
        self.struct_counter += 1
        stype = StructType("_Struct%d" % self.struct_counter)
        stype.spec = (level, subitems)
        self.struct_cache[sig] = stype
        saved_lines, saved_indent = self.lines, self.indent
        self.lines = []
        self.indent = 1
        self.w("static final class %s {" % stype.java_class_name)
        self.indent += 1
        self._build_struct_members(stype, subitems, 0, level)
        self.indent -= 1
        self.w("}")
        self.w()
        self.struct_defs.extend(self.lines)
        self.lines, self.indent = saved_lines, saved_indent
        return stype

    def _struct_signature(self, subitems, level):
        """A hashable signature of a structure shape (level + resolved
        member types, recursively) so structurally-identical
        declarations share one Java class. Built from each member's
        resolved VarInfo, not the raw AST, so two textually-separate
        but equivalent DCLs (e.g. a struct parameter's local redeclare)
        compare equal."""
        parts = [level]
        i = 0
        while i < len(subitems) and subitems[i].level > level:
            it = subitems[i]
            nm = it.names[0]
            is_node = (i + 1 < len(subitems)
                      and subitems[i + 1].level > it.level)
            like_ref = next((v for k, v in it.attrs if k == "LIKE"), None)
            if like_ref is not None:
                # LIKE's target may not be resolvable yet at signature
                # time in every context; keep it simple and always-fresh
                # rather than risk an incorrect cache hit.
                parts.append(("LIKE", nm, id(it)))
                i += 1
            elif is_node:
                j = i + 1
                while j < len(subitems) and subitems[j].level > it.level:
                    j += 1
                parts.append((nm, self._struct_signature(
                    subitems[i + 1:j], it.level)))
                i = j
            else:
                info = self._var_info(it)
                dims = tuple(info.dims) if info.dims is not None else None
                parts.append((nm, info.kind, info.char_len, info.is_bit,
                             info.varying, dims, info.size))
                i += 1
        return tuple(parts)

    def _build_struct_members(self, stype, items, i, parent_level):
        while i < len(items) and items[i].level > parent_level:
            it = items[i]
            nm = it.names[0]
            like_ref = next((v for k, v in it.attrs if k == "LIKE"), None)
            is_node = (i + 1 < len(items) and items[i + 1].level > it.level)
            if like_ref is not None:
                tmpl = self._resolve_like_target(like_ref, stype.members,
                                                 it.lineno)
                level, sub_items = tmpl.spec
                sub_type = self._new_struct_type(sub_items, level)
                i += 1
            elif is_node:
                j = i + 1
                while j < len(items) and items[j].level > it.level:
                    j += 1
                sub_type = self._new_struct_type(items[i + 1:j], it.level)
                i = j
            else:
                info = self._var_info(it)
                self._emit_field(it, {nm: info})
                stype.members[nm] = info
                stype.order.append(nm)
                i += 1
                continue
            stype.members[nm] = sub_type
            stype.order.append(nm)
            self.w("%s %s = new %s();"
                  % (sub_type.java_class_name, sanitize(nm),
                     sub_type.java_class_name))
        return i

    def _resolve_like_target(self, ref, syms_so_far, lineno):
        if not isinstance(ref, N.Ref) or ref.args is not None:
            raise CodegenError("line %d: LIKE target must be a plain "
                               "structure or member name" % lineno)
        info = syms_so_far.get(ref.name)
        if info is not None and info.kind == "struct":
            target = info.struct_type
        else:
            found = self._search_unqualified_in(ref.name, syms_so_far)
            if found is None and self.ctx is not None:
                found = self._search_unqualified(ref.name)
            if found is None or not isinstance(found[1], StructType):
                raise CodegenError("line %d: LIKE %s: not a structure"
                                   % (lineno, ref.name))
            target = found[1]
        if target.spec is None:
            raise CodegenError("line %d: LIKE %s: structure has no "
                               "declaration spec" % (lineno, ref.name))
        return target

    def _search_unqualified_in(self, name, syms_dict):
        """Search just the given scope's structures for an unqualified
        member match (mirrors PLIStructure.find, applied to every
        struct-typed entry in one scope). The path returned is relative
        to the SCOPE (starts with the structure variable's own name),
        not just relative to the structure type."""
        hits = []
        for vname, info in syms_dict.items():
            if info.kind == "struct":
                found = self._find_in_struct(info.struct_type, name)
                if found is not None:
                    path, result = found
                    hits.append(([vname] + path, result))
        if len(hits) > 1:
            raise CodegenError("ambiguous unqualified reference %s" % name)
        return hits[0] if hits else None

    def _search_unqualified(self, name):
        """Search enclosing procedure scopes, innermost first (Ctx
        chain); the first scope with ANY hit wins, matching the
        interpreter's _search_member exactly."""
        ctx = self.ctx
        while ctx is not None:
            hit = self._search_unqualified_in(name, ctx.syms)
            if hit is not None:
                return hit
            ctx = ctx.parent
        return None

    def _find_in_struct(self, stype, name):
        """Mirror PLIStructure.find: a direct member wins immediately;
        otherwise a unique match within nested structures. Returns
        (path_list, VarInfo_or_StructType) or None."""
        if name in stype.members:
            return ([name], stype.members[name])
        hits = []
        for mname, m in stype.members.items():
            if isinstance(m, StructType):
                sub = self._find_in_struct(m, name)
                if sub is not None:
                    hits.append(([mname] + sub[0], sub[1]))
        if len(hits) > 1:
            raise CodegenError("ambiguous reference %s in structure %s"
                               % (name, stype.java_class_name))
        return hits[0] if hits else None

    def _join_path(self, prefix, path):
        parts = ([prefix] if prefix else []) + [sanitize(p) for p in path]
        return ".".join(parts)

    def _build_path_text(self, prefix, path, result, args, lineno):
        """Java expression text for `prefix` qualified by `path`, ending
        at a leaf VarInfo (with [0]/subscript as needed) or a nested
        StructType (plain object reference, no bracket)."""
        base_text = self._join_path(prefix, path[:-1])
        last = sanitize(path[-1])
        full_prefix = (base_text + "." if base_text else "") + last
        if isinstance(result, StructType):
            if args is not None:
                raise CodegenError("line %d: %s is a structure, not an "
                                   "array" % (lineno, path[-1]))
            return (full_prefix, result)
        if args is not None:
            if not result.is_array:
                raise CodegenError("line %d: %s is not an array"
                                   % (lineno, path[-1]))
            offset = self._subscript_index(result, args, full_prefix, lineno)
            return ("%s[(int)(%s)]" % (full_prefix, offset), result)
        if result.is_array:
            return (full_prefix, result)
        return ("%s[0]" % full_prefix, result)

    def _resolve_struct_node(self, node, lineno):
        """For a Ref or Member AST node: returns (java_text, result)
        where result is a VarInfo (java_text already has any [0]/
        subscript applied) or a StructType (java_text is a plain object
        reference). Used wherever code needs to know if something is a
        structure, not just its (text, kind) expr() form."""
        if isinstance(node, N.Ref):
            info = self.ctx.lookup(node.name)
            if info is not None:
                jn = sanitize(node.name)
                if info.kind == "struct":
                    if node.args is not None:
                        raise CodegenError("line %d: %s is a structure, "
                                           "not an array"
                                           % (lineno, node.name))
                    return (jn, info.struct_type)
                return self._build_path_text("", [node.name], info,
                                             node.args, lineno)
            found = self._search_unqualified(node.name)
            if found is None:
                raise CodegenError("line %d: %s is not declared (the Java "
                                   "backend has no implicit-declaration "
                                   "fallback)" % (lineno, node.name))
            path, result = found
            return self._build_path_text("", path, result, node.args, lineno)
        if isinstance(node, N.Member):
            base_text, base_result = self._resolve_struct_node(node.base, lineno)
            if not isinstance(base_result, StructType):
                raise CodegenError("line %d: qualified reference on a "
                                   "non-structure" % lineno)
            found = self._find_in_struct(base_result, node.name)
            if found is None:
                raise CodegenError("line %d: %s has no member %s"
                                   % (lineno, base_result.java_class_name,
                                      node.name))
            path, result = found
            return self._build_path_text(base_text, path, result,
                                         node.args, lineno)
        raise CodegenError("line %d: unsupported structure reference"
                           % lineno)

    def _struct_leaves(self, stype, prefix):
        """(java_text, VarInfo) for every leaf field, in declaration
        order, mirroring PLIStructure.leaves()."""
        out = []
        for nm in stype.order:
            m = stype.members[nm]
            path_prefix = (prefix + "." if prefix else "") + sanitize(nm)
            if isinstance(m, StructType):
                out.extend(self._struct_leaves(m, path_prefix))
            else:
                out.append((path_prefix, m))
        return out

    def _emit_field(self, item, syms):
        info = syms[item.names[0]]
        if info.kind == "file":
            for nm in item.names:
                self.w('private PLI.PLIFile %s = PLI.mkFile("%s", %s);'
                      % (sanitize(nm), nm,
                         "true" if info.file_indexed else "false"))
            return
        raw_init = next((v for k, v in item.attrs if k == "INIT"), None)
        init_vals = expand_init(raw_init) if raw_init is not None else None
        for nm in item.names:
            jt = info.jtype()
            if info.is_array:
                if info.size is None:
                    raise CodegenError("array %s: assumed-size arrays are "
                                       "only valid as parameters" % nm)
                elem = info.jtype()[:-2]
                if init_vals is not None:
                    vals = [self._const_literal(v, info) for v in init_vals]
                    while len(vals) < info.size:
                        vals.append(self._default_literal(info))
                    self.w("private %s %s = {%s};"
                          % (jt, sanitize(nm), ", ".join(vals)))
                else:
                    self.w("private %s %s = new %s[%d];"
                          % (jt, sanitize(nm), elem, info.size))
            else:
                if init_vals is not None:
                    val = self._const_literal(init_vals[0], info)
                else:
                    val = self._default_literal(info)
                self.w("private %s %s = {%s};" % (jt, sanitize(nm), val))

    def _default_literal(self, info):
        return {"long": "0L", "double": "0.0", "string": '""',
               "complex": "PLI.C(0.0, 0.0)", "event": "new PLI.Event()"}[info.kind]

    def _const_literal(self, expr_node, info):
        text, kind = self.expr(expr_node)
        return text

    # ---- statement bodies ----

    def _gen_proc_body(self, body):
        segments = self._flatten_segments(body)
        real_labels = [seg[0] for seg in segments if seg[0] is not None]
        if not real_labels:
            for _, stmts in segments:
                self.gen_stmt_list(stmts)
            return
        for i, (label, _) in enumerate(segments):
            if label is not None:
                self.ctx.top_labels[label] = i
        self.w("int pc = 0;")
        self.w("%s: while (true) {" % self.ctx.dispatch_label)
        self.indent += 1
        self.w("switch (pc) {")
        self.indent += 1
        for i, (label, stmts) in enumerate(segments):
            self.w("case %d: {" % i)
            self.indent += 1
            if label:
                self.w("// label %s" % label)
            self.gen_stmt_list(stmts)
            self.w("}")
            self.indent -= 1
        self.indent -= 1
        self.w("}")
        self.w("break;")
        self.indent -= 1
        self.w("}")

    def _flatten_segments(self, body):
        segments = [[None, []]]
        for stmt in body:
            label = None
            inner = stmt
            if isinstance(stmt, N.Labeled):
                label = stmt.name
                inner = stmt.stmt
            if isinstance(inner, (N.Declare, N.ProcDef, N.FormatStmt)):
                continue
            if label is not None:
                segments.append([label, []])
            if isinstance(inner, N.Null):
                continue
            segments[-1][1].append(inner)
        return segments

    def gen_stmt_list(self, stmts):
        for s in stmts:
            self.gen_stmt(s)

    def gen_stmt(self, stmt):
        if isinstance(stmt, N.Labeled):
            raise CodegenError(
                "line %d: label %r is nested inside a block; the Java "
                "backend only supports labels at a procedure's own top "
                "level" % (stmt.lineno, stmt.name))
        method = getattr(self, "gen_" + stmt.kind, None)
        if method is None:
            raise CodegenError("line %d: %s is not supported by the Java "
                               "backend" % (getattr(stmt, "lineno", 0),
                                           stmt.kind))
        method(stmt)

    def gen_Null(self, stmt):
        pass

    def gen_Declare(self, stmt):
        pass  # handled as fields

    def gen_Assign(self, stmt):
        target = stmt.target
        if isinstance(target, N.Ref) and target.name == "SUBSTR" and target.args:
            base_ref = target.args[0]
            if not isinstance(base_ref, (N.Ref, N.Member)):
                raise CodegenError("line %d: SUBSTR pseudo-variable target "
                                   "must be a plain scalar variable"
                                   % stmt.lineno)
            base_text, base_result = self._resolve_struct_node(
                base_ref, stmt.lineno)
            if isinstance(base_result, StructType) or base_result.is_array:
                raise CodegenError("line %d: SUBSTR pseudo-variable target "
                                   "must be a plain scalar variable"
                                   % stmt.lineno)
            i_text, _ = self.expr(target.args[1])
            if len(target.args) > 2:
                len_text, _ = self.expr(target.args[2])
            else:
                len_text = "(%s.length() - (%s) + 1)" % (base_text, i_text)
            val_text, _ = self.expr(stmt.value)
            self.w("%s = PLI.substrAssign(%s, %s, %s, %s);"
                  % (base_text, base_text, i_text, len_text, val_text))
            return
        if isinstance(target, (N.Ref, N.Member)):
            text, result = self._resolve_struct_node(target, stmt.lineno)
            if isinstance(result, StructType):
                self._gen_struct_assign(result, text, stmt.value, stmt.lineno)
                return
            if target.args is None and result.is_array:
                self._gen_aggregate_assign(result, text, stmt.value,
                                           stmt.lineno)
                return
        val_text, val_kind = self.expr(stmt.value)
        self._gen_store(target, val_text, val_kind, stmt.lineno)

    def _bool_to_string(self, text, val_kind, info):
        if info.kind == "string" and val_kind == "boolean":
            return "PLI.b(%s)" % text
        return text

    def _pad_if_char(self, text, info):
        if info.kind == "string" and not info.is_bit and not info.varying \
                and info.char_len:
            return "PLI.charFixed(%s, %d)" % (text, info.char_len)
        return text

    def _gen_aggregate_assign(self, info, jn, value_node, lineno):
        """Whole-array assignment: A = B; (element-wise copy, same shape
        and kind) or A = expr; (broadcast expr to every element). expr
        is evaluated exactly once into a temp, even though the loop body
        text is emitted once too -- important if expr has side effects
        (e.g. a function call). `jn` may be a dotted structure-member
        path, not just a bare variable name."""
        if isinstance(value_node, (N.Ref, N.Member)) and \
                getattr(value_node, "args", None) is None:
            src_text, src_result = self._resolve_struct_node(
                value_node, lineno)
            if isinstance(src_result, VarInfo) and src_result.is_array:
                if src_result.kind != info.kind:
                    raise CodegenError(
                        "line %d: array assignment requires matching "
                        "element types" % lineno)
                self.w("if (%s.length != %s.length) throw new "
                      "PLI.PLIError(\"ERROR\", \"array assignment: "
                      "extent mismatch\");" % (jn, src_text))
                self.w("for (int _i = 0; _i < %s.length; _i++) "
                      "%s[_i] = %s;"
                      % (jn, jn, self._pad_if_char("%s[_i]" % src_text, info)))
                return
        val_text, val_kind = self.expr(value_node)
        coerced = self._bool_to_string(val_text, val_kind, info)
        tmp = self._new_temp()
        self.w("%s %s = %s;" % (_JAVA_ELEM[info.kind], tmp, coerced))
        self.w("for (int _i = 0; _i < %s.length; _i++) %s[_i] = %s;"
              % (jn, jn, self._pad_if_char(tmp, info)))

    def _gen_struct_assign(self, dst_type, dst_text, value_node, lineno):
        """A = B; where A is a structure. B may be another structure of
        the same shape (leaf-by-leaf copy, mirroring the interpreter's
        _assign_structure) or a scalar broadcast to every leaf (Java's
        static typing means every leaf must share the source's kind --
        narrower than PL/I's automatic per-leaf conversion, but checked
        and reported clearly rather than silently wrong)."""
        src_result = None
        if isinstance(value_node, (N.Ref, N.Member)) and \
                getattr(value_node, "args", None) is None:
            src_text, src_result = self._resolve_struct_node(
                value_node, lineno)
        if isinstance(src_result, StructType):
            dst_leaves = self._struct_leaves(dst_type, dst_text)
            src_leaves = self._struct_leaves(src_result, src_text)
            if len(dst_leaves) != len(src_leaves):
                raise CodegenError(
                    "line %d: structure assignment: %s and %s have "
                    "different shapes" % (lineno, dst_type.java_class_name,
                                          src_result.java_class_name))
            for (dtext, dinfo), (stext, sinfo) in zip(dst_leaves, src_leaves):
                if dinfo.is_array and sinfo.is_array:
                    if dinfo.kind != sinfo.kind:
                        raise CodegenError(
                            "line %d: structure assignment: member shape "
                            "mismatch in %s"
                            % (lineno, dst_type.java_class_name))
                    self.w("for (int _i = 0; _i < %s.length; _i++) "
                          "%s[_i] = %s;"
                          % (dtext, dtext,
                             self._pad_if_char("%s[_i]" % stext, dinfo)))
                elif not dinfo.is_array and not sinfo.is_array:
                    self.w("%s[0] = %s;"
                          % (dtext, self._pad_if_char("%s[0]" % stext, dinfo)))
                else:
                    raise CodegenError(
                        "line %d: structure assignment: member shape "
                        "mismatch in %s" % (lineno, dst_type.java_class_name))
            return
        leaves = self._struct_leaves(dst_type, dst_text)
        if not leaves:
            return
        val_text, val_kind = self.expr(value_node)
        first_kind = leaves[0][1].kind
        coerced = self._bool_to_string(val_text, val_kind, leaves[0][1])
        tmp = self._new_temp()
        self.w("%s %s = %s;" % (_JAVA_ELEM[first_kind], tmp, coerced))
        for dtext, dinfo in leaves:
            if dinfo.kind != first_kind:
                raise CodegenError(
                    "line %d: broadcasting a scalar to structure %s needs "
                    "every member to share the same type (Java backend "
                    "limitation)" % (lineno, dst_type.java_class_name))
            if dinfo.is_array:
                self.w("for (int _i = 0; _i < %s.length; _i++) %s[_i] = %s;"
                      % (dtext, dtext, self._pad_if_char(tmp, dinfo)))
            else:
                self.w("%s[0] = %s;" % (dtext, self._pad_if_char(tmp, dinfo)))

    def _gen_store(self, target, val_text, val_kind, lineno):
        """Assign already-evaluated Java text into a scalar/array-element
        target (Ref, Member, or an unqualified member reference). Does
        NOT handle whole-array/whole-structure targets -- gen_Assign
        routes those to _gen_aggregate_assign/_gen_struct_assign first."""
        if not isinstance(target, (N.Ref, N.Member)):
            raise CodegenError("line %d: unsupported assignment target"
                               % lineno)
        text, result = self._resolve_struct_node(target, lineno)
        if isinstance(result, StructType):
            raise CodegenError("line %d: cannot assign a scalar value to "
                               "a structure" % lineno)
        coerced = self._bool_to_string(val_text, val_kind, result)
        coerced = self._pad_if_char(coerced, result)
        self.w("%s = %s;" % (text, coerced))

    def gen_CallStmt(self, stmt):
        opts = dict((k.upper(), v) for k, v in (getattr(stmt, "opts", None) or []))
        if "EVENT" in opts:
            ev_ref = opts["EVENT"]
            if not isinstance(ev_ref, N.Ref) or ev_ref.args is not None:
                raise CodegenError("line %d: EVENT(...) needs a plain "
                                   "EVENT variable" % stmt.lineno)
            ev_info = self._sym(ev_ref.name, stmt.lineno)
            if ev_info.kind != "event":
                raise CodegenError("line %d: %s is not an EVENT"
                                   % (stmt.lineno, ev_ref.name))
            ev_jn = sanitize(ev_ref.name)
            call_text = self._gen_call(stmt.name, stmt.args, stmt.lineno)
            self.w("%s[0] = new PLI.Event();" % ev_jn)
            self.w("PLI.spawnTask(%s[0], () -> { %s; });" % (ev_jn, call_text))
            return
        call_text = self._gen_call(stmt.name, stmt.args, stmt.lineno)
        self.w("%s;" % call_text)

    def gen_WaitStmt(self, stmt):
        ev_texts = []
        for ref in stmt.refs:
            if not isinstance(ref, N.Ref) or ref.args is not None:
                raise CodegenError("line %d: WAIT needs plain EVENT "
                                   "variables" % stmt.lineno)
            info = self._sym(ref.name, stmt.lineno)
            if info.kind != "event":
                raise CodegenError("line %d: %s is not an EVENT"
                                   % (stmt.lineno, ref.name))
            ev_texts.append("%s[0]" % sanitize(ref.name))
        count = self.expr(stmt.count)[0] if stmt.count is not None else "0"
        self.w("PLI.wait(new PLI.Event[]{%s}, %s);"
              % (", ".join(ev_texts), count))

    # ---- record I/O (CONSECUTIVE / INDEXED only -- see README for the
    # full list of excluded I/O forms: LOCATE, EXCLUSIVE, REGIONAL,
    # EVENT-based async I/O, UNLOCK) ----

    def gen_IOStmt(self, stmt):
        opts = dict((k.upper(), v) for k, v in stmt.opts)
        verb = stmt.verb
        if verb in ("UNLOCK", "LOCATE"):
            raise CodegenError("line %d: %s is not supported by the Java "
                               "backend" % (stmt.lineno, verb))
        if "EVENT" in opts:
            raise CodegenError("line %d: EVENT(...) on record I/O is not "
                               "supported by the Java backend" % stmt.lineno)
        fname = opts.get("FILE")
        if fname is None:
            raise CodegenError("line %d: %s needs FILE(...)"
                               % (stmt.lineno, verb))
        finfo = self._sym(fname, stmt.lineno)
        if finfo.kind != "file":
            raise CodegenError("line %d: %s is not a FILE"
                               % (stmt.lineno, fname))
        jf = sanitize(fname)

        if verb == "OPEN":
            mode = None
            for m in ("INPUT", "OUTPUT", "UPDATE"):
                if m in opts:
                    mode = m
            title_text = "null"
            if opts.get("TITLE") is not None:
                title_text, _ = self.expr(opts["TITLE"])
            self.w("PLI.openFile(%s, %s, %s);"
                  % (jf, java_string_literal(mode) if mode else "null",
                     title_text))
            return
        if verb == "CLOSE":
            self.w("PLI.closeFile(%s);" % jf)
            return
        if verb == "READ":
            into = opts.get("INTO")
            if into is None:
                raise CodegenError("line %d: READ needs INTO(...) (SET(...) "
                                   "for LOCATE-mode BASED variables is not "
                                   "supported by the Java backend)"
                                   % stmt.lineno)
            if finfo.file_indexed:
                if "KEY" in opts:
                    key_text = self._gen_key_text(opts["KEY"])
                    rec_tmp = self._new_temp()
                    self.w("String %s = PLI.readIndexedByKey(%s, %s);"
                          % (rec_tmp, jf, key_text))
                else:
                    pair_tmp = self._new_temp()
                    self.w("String[] %s = PLI.readIndexedSequential(%s);"
                          % (pair_tmp, jf))
                    rec_tmp = self._new_temp()
                    self.w("String %s = %s[1];" % (rec_tmp, pair_tmp))
                    if "KEYTO" in opts:
                        self._gen_keyto_store(opts["KEYTO"],
                                              "%s[0]" % pair_tmp, stmt.lineno)
            else:
                rec_tmp = self._new_temp()
                self.w("String %s = PLI.readConsecutive(%s);" % (rec_tmp, jf))
            self._gen_record_into(into, rec_tmp, stmt.lineno)
            return
        if verb in ("WRITE", "REWRITE"):
            from_ = opts.get("FROM")
            if from_ is None:
                raise CodegenError("line %d: %s needs FROM(...)"
                                   % (stmt.lineno, verb))
            rec_text = self._gen_record_from(from_, stmt.lineno)
            if finfo.file_indexed:
                if verb == "WRITE":
                    keyopt = opts.get("KEYFROM")
                else:
                    keyopt = opts.get("KEY", opts.get("KEYFROM"))
                if keyopt is None:
                    raise CodegenError("line %d: %s on an INDEXED file "
                                       "needs a key" % (stmt.lineno, verb))
                key_text = self._gen_key_text(keyopt)
                call = "PLI.writeIndexed" if verb == "WRITE" \
                    else "PLI.rewriteIndexed"
                self.w("%s(%s, %s, %s);" % (call, jf, key_text, rec_text))
            else:
                if verb == "REWRITE":
                    raise CodegenError("line %d: REWRITE requires an "
                                       "INDEXED file" % stmt.lineno)
                self.w("PLI.writeConsecutive(%s, %s);" % (jf, rec_text))
            return
        if verb == "DELETE":
            if not finfo.file_indexed or "KEY" not in opts:
                raise CodegenError("line %d: DELETE needs an INDEXED file "
                                   "and KEY(...)" % stmt.lineno)
            key_text = self._gen_key_text(opts["KEY"])
            self.w("PLI.deleteIndexed(%s, %s);" % (jf, key_text))
            return
        raise CodegenError("line %d: %s is not supported by the Java "
                           "backend" % (stmt.lineno, verb))

    def _gen_key_text(self, node):
        """Java text for a KEY/KEYFROM expression, converted to the
        String form used as the INDEXED file's map key -- mirrors the
        interpreter's `_file_key` (`to_string(v).strip()`, non-REGIONAL
        case; REGIONAL is not supported by this backend)."""
        text, kind = self.expr(node)
        if kind in ("long", "double"):
            return "PLI.toStr(%s)" % text
        return "(%s).trim()" % text

    def _leaf_width(self, info):
        """Fixed field width for one record-I/O leaf, mirroring the
        interpreter's `_leaf_width` (PICTURE not yet implemented in this
        backend, so that case does not arise here)."""
        if info.kind == "string":
            return info.char_len if isinstance(info.char_len, int) else \
                (8 if info.is_bit else 24)
        if info.kind == "long":
            return 12
        return 24  # double / complex / event

    def _gen_record_from(self, ref, lineno):
        """Java expression text for the record string assembled from a
        WRITE/REWRITE FROM(...) target, mirroring `_record_of_value`."""
        text, result = self._resolve_struct_node(ref, lineno)
        if isinstance(result, StructType):
            parts = []
            for ltext, linfo in self._struct_leaves(result, text):
                justify = "PLI.recNum" if linfo.kind in ("long", "double") \
                    else "PLI.recChar"
                w = self._leaf_width(linfo)
                if linfo.is_array:
                    for idx in range(linfo.size):
                        parts.append("%s(PLI.toStr(%s[%d]), %d)"
                                     % (justify, ltext, idx, w))
                else:
                    parts.append("%s(PLI.toStr(%s[0]), %d)"
                                 % (justify, ltext, w))
            return " + ".join(parts) if parts else '""'
        if result.is_array:
            raise CodegenError("line %d: WRITE/REWRITE FROM a whole array "
                               "is not supported by the Java backend"
                               % lineno)
        return "PLI.toStr(%s)" % text

    def _gen_record_into(self, ref, record_var, lineno):
        """Emit assignment statement(s) filling a READ INTO(...) target
        from the Java String `record_var`, mirroring `_fill_from_record`
        (structure target) / plain `convert()` (scalar target)."""
        if not isinstance(ref, (N.Ref, N.Member)):
            raise CodegenError("line %d: READ INTO target must be a "
                               "variable" % lineno)
        text, result = self._resolve_struct_node(ref, lineno)
        if isinstance(result, StructType):
            pos = 0
            for ltext, linfo in self._struct_leaves(result, text):
                w = self._leaf_width(linfo)
                if linfo.is_array:
                    for idx in range(linfo.size):
                        chunk = "%s.substring(%d, %d)" \
                            % (record_var, pos, pos + w)
                        self._store_string_into_leaf(
                            "%s[%d]" % (ltext, idx), linfo, chunk)
                        pos += w
                else:
                    chunk = "%s.substring(%d, %d)" % (record_var, pos, pos + w)
                    self._store_string_into_leaf("%s[0]" % ltext, linfo, chunk)
                    pos += w
            return
        if result.is_array:
            raise CodegenError("line %d: READ INTO a whole array is not "
                               "supported by the Java backend" % lineno)
        self._store_string_into_leaf(text, result, record_var)

    def _gen_keyto_store(self, ref, text_expr, lineno):
        if not isinstance(ref, (N.Ref, N.Member)):
            raise CodegenError("line %d: KEYTO target must be a plain "
                               "scalar variable" % lineno)
        ttext, tresult = self._resolve_struct_node(ref, lineno)
        if isinstance(tresult, StructType) or tresult.is_array:
            raise CodegenError("line %d: KEYTO target must be a plain "
                               "scalar variable" % lineno)
        self._store_string_into_leaf(ttext, tresult, text_expr)

    def _store_string_into_leaf(self, lhs, info, chunk_text):
        """Store a Java String expression `chunk_text` into scalar leaf
        `lhs`, converting to the leaf's declared type -- mirrors
        `convert(str_value, decl)` as used by `_fill_from_record`."""
        if info.kind == "long":
            tmp = self._new_temp()
            self.w("String %s = (%s).trim();" % (tmp, chunk_text))
            self.w("%s = %s.isEmpty() ? 0L : Long.parseLong(%s);"
                  % (lhs, tmp, tmp))
        elif info.kind == "double":
            tmp = self._new_temp()
            self.w("String %s = (%s).trim();" % (tmp, chunk_text))
            self.w("%s = %s.isEmpty() ? 0.0 : Double.parseDouble(%s);"
                  % (lhs, tmp, tmp))
        else:
            self.w("%s = %s;" % (lhs, self._pad_if_char(chunk_text, info)))

    def _gen_call(self, name, args, lineno):
        jname = sanitize(name)
        arg_texts = []
        for a in args:
            arg_texts.append(self._arg_expr(a))
        return "new %s(%s).invoke(%s)" % (jname, "", ", ".join(arg_texts))

    def _arg_expr(self, node):
        byref = self._byref_arg_text(node, getattr(node, "lineno", 0))
        if byref is not None:
            return byref
        text, kind = self.expr(node)
        java_elem = _JAVA_ELEM.get(kind, "String" if kind == "bitstring" else None)
        if java_elem is None:
            raise CodegenError("cannot pass a %s expression as an argument"
                               % kind)
        return "new %s[]{%s}" % (java_elem, text)

    def _byref_arg_text(self, node, lineno):
        """Java text for passing a plain variable/member reference BY
        REFERENCE as a CALL argument (the box/array/object itself, not a
        copy) -- None if `node` isn't simple enough for this, in which
        case the caller falls back to a dummy (copy) argument."""
        if not isinstance(node, (N.Ref, N.Member)) or node.args is not None:
            return None
        try:
            text, result = self._resolve_struct_node(node, lineno)
        except CodegenError:
            return None
        if isinstance(result, StructType):
            return text
        return text[:-3] if text.endswith("[0]") else text

    def gen_If(self, stmt):
        cond, kind = self.expr(stmt.cond)
        self.w("if (%s) {" % self._as_bool(cond, kind))
        self.indent += 1
        self.gen_stmt(stmt.then)
        self.indent -= 1
        if stmt.els is not None:
            self.w("} else {")
            self.indent += 1
            self.gen_stmt(stmt.els)
            self.indent -= 1
        self.w("}")

    def gen_Block(self, stmt):
        for s in stmt.body:
            self.gen_stmt(s)

    def gen_DoWhile(self, stmt, label=None):
        whiles = [e for k, e in stmt.conds if k == "WHILE"]
        untils = [e for k, e in stmt.conds if k == "UNTIL"]
        if whiles and untils:
            raise CodegenError("line %d: combined DO WHILE/UNTIL is not "
                               "supported by the Java backend" % stmt.lineno)
        jlabel = self._push_loop(label)
        if untils:
            cond, kind = self.expr(untils[0])
            self.w("%s: do {" % jlabel)
            self.indent += 1
            self.gen_stmt_list(stmt.body)
            self.indent -= 1
            self.w("} while (!(%s));" % self._as_bool(cond, kind))
        else:
            cond, kind = self.expr(whiles[0]) if whiles else ("true", "long")
            self.w("%s: while (%s) {" % (jlabel, self._as_bool(cond, kind)
                                         if whiles else "true"))
            self.indent += 1
            self.gen_stmt_list(stmt.body)
            self.indent -= 1
            self.w("}")
        self._pop_loop()

    def gen_DoIter(self, stmt, label=None):
        if len(stmt.specs) != 1:
            raise CodegenError("line %d: multiple DO specifications are "
                               "not supported by the Java backend"
                               % stmt.lineno)
        spec = stmt.specs[0]
        if getattr(spec, "repeat", None) is not None:
            raise CodegenError("line %d: DO ... REPEAT is not supported by "
                               "the Java backend" % stmt.lineno)
        if spec.conds:
            raise CodegenError("line %d: DO ... TO ... WHILE/UNTIL is not "
                               "supported by the Java backend" % stmt.lineno)
        info = self._sym(stmt.var, stmt.lineno)
        jv = sanitize(stmt.var)
        start, _ = self.expr(spec.start)
        by_sign = 1
        by_text = "1"
        if spec.by is not None:
            if isinstance(spec.by, N.Num) and isinstance(spec.by.value, (int, float)):
                by_sign = 1 if spec.by.value >= 0 else -1
                by_text, _ = self.expr(spec.by)
            elif isinstance(spec.by, N.UnOp) and spec.by.op == "MINUS" \
                    and isinstance(spec.by.operand, N.Num):
                by_sign = -1
                by_text, _ = self.expr(spec.by)
            else:
                raise CodegenError("line %d: DO BY must be a constant "
                                   "literal for the Java backend"
                                   % stmt.lineno)
        jlabel = self._push_loop(label)
        self.w("%s[0] = %s;" % (jv, start))
        if spec.to is not None:
            to, _ = self.expr(spec.to)
            op = "<=" if by_sign >= 0 else ">="
            self.w("%s: for (; %s[0] %s (%s); %s[0] += %s) {"
                  % (jlabel, jv, op, to, jv, by_text))
        else:
            self.w("%s: for (;;) {" % jlabel)
        self.indent += 1
        self.gen_stmt_list(stmt.body)
        self.indent -= 1
        self.w("}")
        self._pop_loop()

    def _push_loop(self, pli_label):
        self.loop_counter += 1
        jlabel = "loop%d" % self.loop_counter
        self.ctx.loop_stack.append((pli_label, jlabel))
        return jlabel

    def _pop_loop(self):
        self.ctx.loop_stack.pop()

    def gen_Select(self, stmt):
        subject_text = subject_kind = None
        if stmt.subject is not None:
            subject_text, subject_kind = self.expr(stmt.subject)
        first = True
        for exprs, body in stmt.whens:
            conds = []
            for e in exprs:
                text, kind = self.expr(e)
                if subject_text is None:
                    conds.append(self._as_bool(text, kind))
                else:
                    conds.append(self._eq(subject_text, subject_kind, text, kind))
            kw = "if" if first else "} else if"
            self.w("%s (%s) {" % (kw, " || ".join(conds)))
            self.indent += 1
            self.gen_stmt(body)
            self.indent -= 1
            first = False
        if stmt.otherwise is not None:
            self.w("} else {")
            self.indent += 1
            self.gen_stmt(stmt.otherwise)
            self.indent -= 1
        else:
            self.w("} else {")
            self.indent += 1
            self.w('throw new PLI.PLIError("ERROR", '
                  '"SELECT: no WHEN matched and no OTHERWISE");')
            self.indent -= 1
        self.w("}")

    def gen_Goto(self, stmt):
        if stmt.label not in self.ctx.top_labels:
            raise CodegenError(
                "line %d: GOTO %s: target is not a top-level label of "
                "this procedure (jumps into nested blocks are not "
                "supported by the Java backend)" % (stmt.lineno, stmt.label))
        self.w("pc = %d; continue %s;"
              % (self.ctx.top_labels[stmt.label], self.ctx.dispatch_label))

    def gen_Return(self, stmt):
        if stmt.value is None:
            self.w("return;")
        else:
            text, kind = self.expr(stmt.value)
            if getattr(self.ctx, "ret_kind", None) is None:
                # RETURN(x) in a procedure without RETURNS: like the
                # interpreter, evaluate x and discard it (a void method
                # can't `return x;`, e.g. hello.pli's return(0))
                self.w("{ Object _discard = %s; }" % text)
                self.w("return;")
            else:
                self.w("return %s;" % text)

    def gen_Stop(self, stmt):
        # System.exit() bypasses the main()'s try/finally, so the final
        # flushLine() there would never run; flush explicitly first.
        self.w("PLI.flushLine(); System.exit(0);")

    def gen_Leave(self, stmt):
        jlabel = self._find_loop(stmt.label)
        self.w("break %s;" % jlabel)

    def gen_Iterate(self, stmt):
        jlabel = self._find_loop(stmt.label)
        self.w("continue %s;" % jlabel)

    def _find_loop(self, pli_label):
        if pli_label is None:
            if not self.ctx.loop_stack:
                raise CodegenError("LEAVE/ITERATE outside any loop")
            return self.ctx.loop_stack[-1][1]
        for lbl, jlabel in reversed(self.ctx.loop_stack):
            if lbl == pli_label:
                return jlabel
        raise CodegenError("LEAVE/ITERATE %s: no such enclosing loop label"
                           % pli_label)

    def gen_Put(self, stmt):
        if any(c[0] == "FILE" for c in stmt.clauses):
            raise CodegenError("line %d: PUT FILE(...) (record/stream file "
                               "I/O) is not supported by the Java backend"
                               % stmt.lineno)
        string_target = next((c[1] for c in stmt.clauses if c[0] == "STRING"),
                             None)
        if string_target is not None:
            self.w("PLI.beginStringCapture();")
            self.w("try {")
            self.indent += 1
            self._gen_put_clauses(
                [c for c in stmt.clauses if c[0] != "STRING"], stmt.lineno)
            self.indent -= 1
            self.w("} finally {")
            self.indent += 1
            tmp = self._new_temp()
            self.w("String %s = PLI.endStringCapture();" % tmp)
            self._gen_store(string_target, tmp, "string", stmt.lineno)
            self.indent -= 1
            self.w("}")
            return
        self._gen_put_clauses(stmt.clauses, stmt.lineno)

    def _gen_put_clauses(self, clauses, lineno):
        for clause in clauses:
            kind = clause[0]
            if kind == "PAGE":
                self.w("PLI.skip();")
            elif kind == "SKIP":
                if clause[1] is not None:
                    n, _ = self.expr(clause[1])
                    self.w("PLI.skip(%s);" % n)
                else:
                    self.w("PLI.skip();")
            elif kind == "LIST":
                args = []
                for e in clause[1]:
                    for text, k in self._flatten_put_list_item(e, lineno):
                        if k == "bitstring":
                            text = "PLI.asBits(%s)" % text
                        args.append(text)
                self.w("PLI.putList(%s);" % ", ".join(args))
            elif kind == "EDIT":
                self._gen_put_edit(clause[1], clause[2])
            elif kind == "DATA":
                if clause[1] is None:
                    raise CodegenError(
                        "line %d: PUT DATA without an explicit list is "
                        "not supported by the Java backend" % lineno)
                args = []
                for ref in clause[1]:
                    name_java, value_text, value_kind = \
                        self._data_pair(ref, lineno)
                    if value_kind == "bitstring":
                        value_text = "PLI.asBits(%s)" % value_text
                    args.append(name_java)
                    args.append(value_text)
                self.w("PLI.putData(%s);" % ", ".join(args))
            else:
                raise CodegenError("PUT %s is not supported by the Java "
                                   "backend" % kind)

    def _flatten_put_list_item(self, e, lineno):
        """Expand a PUT LIST item into a flat list of (java_text, kind)
        pairs: a bare whole array or structure reference unrolls (at
        codegen time) into its individual elements/leaves, matching the
        interpreter's PUT LIST behavior (list(arr.data) / leaf_values());
        anything else is a single item."""
        if isinstance(e, (N.Ref, N.Member)) and e.args is None:
            text, result = self._resolve_struct_node(e, lineno)
            if isinstance(result, StructType):
                out = []
                for ltext, linfo in self._struct_leaves(result, text):
                    if linfo.is_array:
                        out.extend(
                            self._flatten_array_leaf(ltext, linfo, lineno))
                    else:
                        out.append(("%s[0]" % ltext, self._ref_kind(linfo)))
                return out
            if result.is_array:
                return self._flatten_array_leaf(text, result, lineno)
        text, kind = self.expr(e)
        return [(text, kind)]

    def _flatten_array_leaf(self, jn, info, lineno):
        if info.dims is None:
            raise CodegenError(
                "line %d: PUT LIST/PUT DATA on a whole assumed-size "
                "array is not supported by the Java backend" % lineno)
        k = self._ref_kind(info)
        return [("%s[%d]" % (jn, idx), k) for idx in range(info.size)]

    def _data_pair(self, ref, lineno):
        """(java_name_expr, java_value_expr, value_kind) for one PUT/GET
        DATA list entry -- a plain scalar or a single array element,
        including a structure member (e.g. EMP.SALARY)."""
        if not isinstance(ref, (N.Ref, N.Member)):
            raise CodegenError("line %d: PUT/GET DATA list must be plain "
                               "variable or array-element references"
                               % lineno)
        text, result = self._resolve_struct_node(ref, lineno)
        if isinstance(result, StructType):
            raise CodegenError("line %d: PUT/GET DATA on a whole "
                               "structure is not supported by the Java "
                               "backend" % lineno)
        display_name = self._data_display_name(ref)
        if ref.args is not None:
            sub_texts = [self.expr(a)[0] for a in ref.args]
            parts = [java_string_literal(display_name + "(")]
            for i, st in enumerate(sub_texts):
                if i:
                    parts.append('","')
                parts.append("(%s)" % st)
            parts.append('")"')
            name_java = " + ".join(parts)
        elif result.is_array:
            raise CodegenError("line %d: PUT/GET DATA on a whole array "
                               "(%s) is not supported by the Java backend"
                               % (lineno, display_name))
        else:
            name_java = java_string_literal(display_name)
        return name_java, text, self._ref_kind(result)

    def _data_display_name(self, node):
        if isinstance(node, N.Ref):
            return node.name
        return self._data_display_name(node.base) + "." + node.name

    def _expand_formats(self, items, depth=0):
        """Expand (n)FMT repetition groups and R(label) remote FORMAT
        references into a flat list of plain format items."""
        if depth > 8:
            raise CodegenError("format item nesting too deep")
        out = []
        for it in items:
            name = it.name.upper()
            if name == "REP":
                count_node, body = it.args
                n = const_int(count_node, "format repetition count")
                for _ in range(max(n, 0)):
                    out.extend(self._expand_formats(body, depth + 1))
            elif name == "R":
                if not it.args or not isinstance(it.args[0], N.Ref):
                    raise CodegenError("R(...) format item needs a FORMAT "
                                       "label")
                label = it.args[0].name
                fmt_items = self.ctx.format_defs.get(label)
                if fmt_items is None:
                    raise CodegenError("R(%s): no FORMAT statement with "
                                       "that label in this procedure"
                                       % label)
                out.extend(self._expand_formats(fmt_items, depth + 1))
            else:
                out.append(it)
        return out

    def _gen_put_edit(self, items, formats):
        formats = self._expand_formats(formats)
        fi = 0
        for item in items:
            # consume control formats (X, COL, SKIP) before each data item,
            # exactly like the interpreter's _put_edit
            while True:
                f = formats[fi % len(formats)]
                name = f.name.upper()
                args = [self.expr(a)[0] for a in f.args]
                if name == "X":
                    self.w("PLI.editX(%s);" % args[0])
                elif name in ("COL", "COLUMN"):
                    self.w("PLI.editCol(%s);" % args[0])
                elif name == "SKIP":
                    self.w("PLI.skip(%s);" % (args[0] if args else "1"))
                else:
                    break
                fi += 1
            text, kind = self.expr(item)
            if name == "A":
                self.w("PLI.editA(%s%s);"
                      % (text, ", " + args[0] if args else ""))
            elif name == "F":
                if len(args) == 2:
                    self.w("PLI.editF(%s, %s, %s);" % (text, args[0], args[1]))
                elif len(args) == 1:
                    self.w("PLI.editF(%s, %s);" % (text, args[0]))
                else:
                    self.w("PLI.editF(%s);" % text)
            else:
                raise CodegenError("PUT EDIT format item %s is not "
                                   "supported by the Java backend" % name)
            fi += 1

    def gen_Get(self, stmt):
        if any(c[0] == "FILE" for c in stmt.clauses):
            raise CodegenError("line %d: GET FILE(...) (record/stream file "
                               "I/O) is not supported by the Java backend"
                               % stmt.lineno)
        string_src = next((c[1] for c in stmt.clauses if c[0] == "STRING"),
                          None)
        if string_src is not None:
            text, _ = self.expr(string_src)
            self.w("PLI.pushStringInput(%s);" % text)
            self.w("try {")
            self.indent += 1
            for clause in stmt.clauses:
                if clause[0] == "LIST":
                    self._gen_get_list(clause[1], stmt.lineno)
                elif clause[0] != "STRING":
                    raise CodegenError("GET STRING(...) %s is not "
                                       "supported by the Java backend"
                                       % clause[0])
            self.indent -= 1
            self.w("} finally { PLI.popStringInput(); }")
            return
        for clause in stmt.clauses:
            if clause[0] == "LIST":
                self._gen_get_list(clause[1], stmt.lineno)
            elif clause[0] == "DATA":
                self._gen_get_data(clause[1], stmt.lineno)
            else:
                raise CodegenError("GET %s is not supported by the Java "
                                   "backend" % clause[0])

    def _gen_get_list(self, refs, lineno):
        for ref in refs:
            if not isinstance(ref, N.Ref) or ref.args is not None:
                raise CodegenError("line %d: GET LIST target must be a "
                                   "plain scalar variable" % lineno)
            info = self._sym(ref.name, lineno)
            jn = sanitize(ref.name)
            getter = {"long": "getLong", "double": "getDouble",
                     "string": "getString"}[info.kind]
            self.w("%s[0] = PLI.%s();" % (jn, getter))

    def _gen_get_data(self, refs, lineno):
        if refs is None:
            raise CodegenError("line %d: GET DATA without an explicit "
                               "list is not supported by the Java backend"
                               % lineno)
        tmp = self._new_temp()
        self.w("java.util.Map<String, String> %s = PLI.getDataMap();" % tmp)
        for ref in refs:
            if not isinstance(ref, N.Ref) or ref.args is not None:
                raise CodegenError("line %d: GET DATA list must be plain "
                                   "scalar variables (the Java backend "
                                   "does not support array elements here)"
                                   % lineno)
            info = self._sym(ref.name, lineno)
            jn = sanitize(ref.name)
            getter = {"long": "parseLong", "double": "parseDouble",
                     "string": "parseString"}[info.kind]
            self.w('%s[0] = PLI.%s(%s, "%s");'
                  % (jn, getter, tmp, ref.name))

    # ---- expressions: returns (java_text, kind) ----

    def expr(self, node):
        method = getattr(self, "eval_" + node.kind, None)
        if method is None:
            raise CodegenError("expression %s is not supported by the "
                               "Java backend" % node.kind)
        return method(node)

    def eval_Num(self, node):
        v = node.value
        if isinstance(v, complex):
            return ("PLI.C(%r, %r)" % (v.real, v.imag), "complex")
        if isinstance(v, FixedDec):
            return (repr(float(v)), "double")
        if isinstance(v, int):
            return ("%dL" % v, "long")
        return (repr(float(v)), "double")

    def eval_Str(self, node):
        return (java_string_literal(node.value), "string")

    def eval_Bits(self, node):
        return (java_string_literal(node.value), "bitstring")

    @staticmethod
    def _ref_kind(info):
        return "bitstring" if info.is_bit else info.kind

    def eval_Ref(self, node):
        name = node.name
        info = self.ctx.lookup(name)
        if info is not None:
            if info.kind == "struct":
                if node.args is not None:
                    raise CodegenError("%s is a structure, not an array"
                                       % name)
                return (sanitize(name), "struct")
            jn = sanitize(name)
            k = self._ref_kind(info)
            if node.args is not None:
                if not info.is_array:
                    raise CodegenError("%s is not an array" % name)
                offset = self._subscript_index(info, node.args, jn,
                                               getattr(node, "lineno", 0))
                return ("%s[(int)(%s)]" % (jn, offset), k)
            if info.is_array:
                return (jn, k + "[]")
            return ("%s[0]" % jn, k)
        if node.args is not None:
            return self._builtin_or_call(name, node.args)
        # unqualified reference to a structure member, e.g. FIRST meaning
        # EMP.NAME.FIRST
        found = self._search_unqualified(name)
        if found is not None:
            path, result = found
            text, _ = self._build_path_text("", path, result, None,
                                            getattr(node, "lineno", 0))
            if isinstance(result, StructType):
                return (text, "struct")
            return (text, self._ref_kind(result))
        raise CodegenError("%s is not declared (the Java backend has no "
                           "implicit-declaration fallback)" % name)

    def eval_Member(self, node):
        text, result = self._resolve_struct_node(node, node.lineno)
        if isinstance(result, StructType):
            return (text, "struct")
        return (text, self._ref_kind(result))

    def _subscript_index(self, info, args, jn, lineno):
        """Java expression text for the flat, bounds-checked, 0-based
        array offset given the PL/I subscript AST nodes (row-major for
        multi-dimensional arrays)."""
        if info.dims is None:
            # 1-D assumed-size (*) parameter: bounds are 1..array length
            if len(args) != 1:
                raise CodegenError("line %d: wrong number of subscripts "
                                   "for assumed-size array" % lineno)
            sub, _ = self.expr(args[0])
            return "PLI.idx1(%s, %s.length)" % (sub, jn)
        if len(args) != len(info.dims):
            raise CodegenError("line %d: wrong number of subscripts (%d "
                               "for %d dimension(s))"
                               % (lineno, len(args), len(info.dims)))
        sub_texts = [self.expr(a)[0] for a in args]
        parts = ["PLI.idx(%s, %dL, %dL)" % (sub_texts[i], info.dims[i][0],
                                            info.dims[i][1])
                for i in range(len(info.dims))]
        expr = parts[0]
        for i in range(1, len(info.dims)):
            extent = info.dims[i][1] - info.dims[i][0] + 1
            expr = "((%s) * %d + %s)" % (expr, extent, parts[i])
        return expr

    def _sym(self, name, lineno):
        info = self.ctx.lookup(name)
        if info is None:
            raise CodegenError("line %d: %s is not declared" % (lineno, name))
        return info

    _BUILTIN_MAP = {
        "SUBSTR": ("substr", "string"),
        "LENGTH": ("length", "long"),
        "INDEX": ("index", "long"),
        "TRIM": ("trim", "string"),
        "LOWERCASE": ("lower", "string"),
        "UPPERCASE": ("upper", "string"),
        "ABS": ("abs", None),
        "MOD": ("mod", "long"),
        "MIN": ("min", None),
        "MAX": ("max", None),
        "SQRT": ("sqrt", "double"),
        "TRUNC": ("trunc", "long"),
        "CEIL": ("ceil", "long"),
        "FLOOR": ("floor", "long"),
        "ROUND": ("round", "long"),
        "REPEAT": ("repeatPlus", "string"),
        "COPY": ("repeatStr", "string"),
        "VERIFY": ("verify", "long"),
        "TRANSLATE": ("translate", "string"),
    }

    def _builtin_or_call(self, name, args):
        if name in ("HBOUND", "LBOUND", "DIM"):
            ref = args[0]
            if not isinstance(ref, N.Ref):
                raise CodegenError("%s requires a plain array argument" % name)
            info = self._sym(ref.name, 0)
            if not info.is_array:
                raise CodegenError("%s: %s is not an array" % (name, ref.name))
            jn = sanitize(ref.name)
            dim_no = 1
            if len(args) > 1:
                dim_no = const_int(args[1], "%s dimension number" % name)
            if info.dims is None:
                if dim_no != 1:
                    raise CodegenError("%s: %s has no known dimension %d "
                                       "(assumed-size array)"
                                       % (name, ref.name, dim_no))
                if name == "LBOUND":
                    return ("1L", "long")
                return ("PLI.hbound(%s)" % jn, "long")
            if dim_no < 1 or dim_no > len(info.dims):
                raise CodegenError("%s: %s has no dimension %d"
                                   % (name, ref.name, dim_no))
            lo, hi = info.dims[dim_no - 1]
            if name == "LBOUND":
                return ("%dL" % lo, "long")
            if name == "HBOUND":
                return ("%dL" % hi, "long")
            return ("%dL" % (hi - lo + 1), "long")
        if name in ("REAL", "IMAG", "CONJG"):
            text, kind = self.expr(args[0])
            ctext = text if kind == "complex" else "PLI.C(%s)" % text
            if name == "REAL":
                return ("(%s).re" % ctext, "double")
            if name == "IMAG":
                return ("(%s).im" % ctext, "double")
            return ("PLI.cConjg(%s)" % ctext, "complex")
        if name == "COMPLEX":
            re_text = self.expr(args[0])[0]
            im_text = self.expr(args[1])[0] if len(args) > 1 else "0.0"
            return ("PLI.C(%s, %s)" % (re_text, im_text), "complex")
        if name in ("COMPLETION", "STATUS"):
            ref = args[0]
            if not isinstance(ref, N.Ref) or ref.args is not None:
                raise CodegenError("%s needs a plain EVENT variable" % name)
            info = self._sym(ref.name, 0)
            if info.kind != "event":
                raise CodegenError("%s: %s is not an EVENT"
                                   % (name, ref.name))
            jn = sanitize(ref.name)
            if name == "COMPLETION":
                return ("PLI.completion(%s[0])" % jn, "boolean")
            return ("PLI.status(%s[0])" % jn, "long")
        arg_texts = [self.expr(a) for a in args]
        if name == "ABS" and arg_texts and arg_texts[0][1] == "complex":
            return ("PLI.cAbs(%s)" % arg_texts[0][0], "double")
        if name in self._BUILTIN_MAP:
            jfunc, forced_kind = self._BUILTIN_MAP[name]
            texts = [t for t, _ in arg_texts]
            kind = forced_kind or arg_texts[0][1]
            return ("PLI.%s(%s)" % (jfunc, ", ".join(texts)), kind)
        # otherwise: a procedure call used as an expression
        if name not in self.ret_kinds:
            raise CodegenError("%s is not declared and is not a known "
                               "procedure or builtin" % name)
        if self.ret_kinds[name] is None:
            raise CodegenError("%s is a void procedure and cannot be used "
                               "in an expression" % name)
        arg_strs = [self._arg_expr(a) for a in args]
        return ("new %s().invoke(%s)" % (sanitize(name), ", ".join(arg_strs)),
               self.ret_kinds[name])

    def eval_UnOp(self, node):
        text, kind = self.expr(node.operand)
        if node.op == "MINUS":
            if kind == "complex":
                return ("PLI.cNeg(%s)" % text, "complex")
            return ("(-(%s))" % text, kind)
        if node.op == "PLUS":
            return (text, kind)
        if node.op == "NOT":
            if kind == "complex":
                raise CodegenError("NOT is not supported on COMPLEX operands")
            if kind == "bitstring":
                return ("PLI.bitNot(%s)" % text, "bitstring")
            return ("(!(%s))" % self._as_bool(text, kind), "boolean")
        raise CodegenError("unary operator %s not supported" % node.op)

    def eval_BinOp(self, node):
        op = node.op
        ltext, lkind = self.expr(node.left)
        if op in ("AND", "OR"):
            rtext, rkind = self.expr(node.right)
            if lkind == "bitstring" and rkind == "bitstring":
                jfunc = "bitAnd" if op == "AND" else "bitOr"
                return ("PLI.%s(%s, %s)" % (jfunc, ltext, rtext), "bitstring")
            lb = self._as_bool(ltext, lkind)
            rb = self._as_bool(rtext, rkind)
            jop = "&&" if op == "AND" else "||"
            return ("(%s %s %s)" % (lb, jop, rb), "boolean")
        rtext, rkind = self.expr(node.right)
        if op == "CONCAT":
            kind = "bitstring" if lkind == rkind == "bitstring" else "string"
            return ("PLI.concat(%s, %s)"
                  % (self._as_concat_string(ltext, lkind),
                     self._as_concat_string(rtext, rkind)), kind)
        if op in ("EQ", "NE", "LT", "LE", "GT", "GE"):
            return (self._compare(op, ltext, lkind, rtext, rkind), "boolean")
        if lkind == "complex" or rkind == "complex":
            return self._complex_binop(op, ltext, lkind, rtext, rkind,
                                       node.lineno)
        if lkind in ("string", "bitstring") or rkind in ("string", "bitstring"):
            raise CodegenError("operator %s not supported on CHAR/BIT "
                               "operands" % op)
        if op == "PLUS":
            return ("(%s + %s)" % (ltext, rtext), self._num_kind(lkind, rkind))
        if op == "MINUS":
            return ("(%s - %s)" % (ltext, rtext), self._num_kind(lkind, rkind))
        if op == "STAR":
            return ("(%s * %s)" % (ltext, rtext), self._num_kind(lkind, rkind))
        if op == "SLASH":
            return ("PLI.zdiv((double)(%s), (double)(%s))" % (ltext, rtext),
                   "double")
        if op == "POW":
            return ("Math.pow((double)(%s), (double)(%s))" % (ltext, rtext),
                   "double")
        raise CodegenError("operator %s not supported" % op)

    def _num_kind(self, a, b):
        return "double" if "double" in (a, b) else "long"

    def _complex_binop(self, op, ltext, lkind, rtext, rkind, lineno):
        lc = ltext if lkind == "complex" else "PLI.C(%s)" % ltext
        rc = rtext if rkind == "complex" else "PLI.C(%s)" % rtext
        if op == "PLUS":
            return ("PLI.cAdd(%s, %s)" % (lc, rc), "complex")
        if op == "MINUS":
            return ("PLI.cSub(%s, %s)" % (lc, rc), "complex")
        if op == "STAR":
            return ("PLI.cMul(%s, %s)" % (lc, rc), "complex")
        if op == "SLASH":
            return ("PLI.cDiv(%s, %s)" % (lc, rc), "complex")
        raise CodegenError("line %d: operator %s not supported on COMPLEX "
                           "operands" % (lineno, op))

    def _compare(self, op, ltext, lkind, rtext, rkind):
        if lkind == "complex" or rkind == "complex":
            lc = ltext if lkind == "complex" else "PLI.C(%s)" % ltext
            rc = rtext if rkind == "complex" else "PLI.C(%s)" % rtext
            if op == "EQ":
                return "(%s).equals(%s)" % (lc, rc)
            if op == "NE":
                return "(!(%s).equals(%s))" % (lc, rc)
            raise CodegenError("ordering comparisons (< <= > >=) on "
                               "COMPLEX are not supported by the Java "
                               "backend")
        if lkind == "bitstring" or rkind == "bitstring":
            if op == "EQ":
                return "(%s).equals(%s)" % (ltext, rtext)
            if op == "NE":
                return "(!(%s).equals(%s))" % (ltext, rtext)
            raise CodegenError("ordering comparisons (< <= > >=) on BIT "
                               "strings are not supported by the Java "
                               "backend")
        if lkind == "string" or rkind == "string":
            if op == "EQ":
                return "PLI.charEq(%s, %s)" % (ltext, rtext)
            if op == "NE":
                return "(!PLI.charEq(%s, %s))" % (ltext, rtext)
            jop = {"LT": "<", "LE": "<=", "GT": ">", "GE": ">="}[op]
            return "(PLI.charCmp(%s, %s) %s 0)" % (ltext, rtext, jop)
        jop = {"EQ": "==", "NE": "!=", "LT": "<", "LE": "<=",
              "GT": ">", "GE": ">="}[op]
        return "(%s %s %s)" % (ltext, jop, rtext)

    def _eq(self, ltext, lkind, rtext, rkind):
        return self._compare("EQ", ltext, lkind, rtext, rkind)

    def _as_concat_string(self, text, kind):
        """Java text for one `||` operand converted to String, mirroring
        the interpreter's `to_string()` (CONCAT always stringifies both
        sides, even numeric ones -- e.g. `'L00' || I`)."""
        if kind in ("string", "bitstring"):
            return text
        if kind in ("long", "double"):
            return "PLI.toStr(%s)" % text
        if kind == "boolean":
            return "PLI.b(%s)" % text
        raise CodegenError("CONCAT (||) with a %s operand is not "
                           "supported by the Java backend" % kind)

    def _as_bool(self, text, kind):
        if kind == "boolean":
            return text
        if kind in ("string", "bitstring"):
            return "PLI.bitTrue(%s)" % text
        if kind == "complex":
            raise CodegenError("a COMPLEX value cannot be used where a "
                               "condition (BIT/boolean) is expected")
        return "((%s) != 0)" % text


def generate(ast, class_name):
    return JavaCodeGen().generate(ast, class_name)
