"""PL/I scalar value algebra: value types, conversion, operators.

The interface is small:

    convert(value, decl)          assignment conversion to a declared type
    operate(op, left, right, ln)  binary operator on two scalar values
    unary(op, value)              unary operator on a scalar value
    compare(op, left, right)      comparison -> '1'B / '0'B
    to_number / to_string / to_bits / is_true / format_number

Everything here is a pure function of its arguments, except that
conditions are raised as PLICondition and the (NOxxx): prefix state in
DISABLED is consulted (SIZE).  Aggregates (arrays, structures) are NOT
handled here: the interpreter broadcasts over them and calls in per
element.  No interpreter state is needed, so this module is tested
directly (tests/test_values.py) without running PL/I programs.
"""
import math
import operator
import re
import struct
import threading

from .picture import PicStr, PictureError
from .fixeddec import FixedDec, FixedOverflow, SizeError


class PLIError(Exception):
    pass


class BitStr(str):
    """A PL/I bit string: '0'/'1' characters."""
    def __repr__(self):
        return "'%s'B" % str.__str__(self)


B1, B0 = BitStr("1"), BitStr("0")     # comparison results (immutable)
CMP_OPS = {"EQ": operator.eq, "NE": operator.ne, "LT": operator.lt,
           "LE": operator.le, "GT": operator.gt, "GE": operator.ge}


# ---- conditions -------------------------------------------------------------

CONDITION_CODES = {
    "FINISH": 4, "ERROR": 9, "KEY": 50, "ENDFILE": 70, "ENDPAGE": 90,
    "OVERFLOW": 300, "FIXEDOVERFLOW": 310, "ZERODIVIDE": 320,
    "UNDERFLOW": 330, "SIZE": 340, "STRINGRANGE": 350,
    "CONDITION": 500, "SUBSCRIPTRANGE": 520, "CONVERSION": 612,
    "UNDEFINEDFILE": 80, "RECORD": 20, "TRANSMIT": 40,
}


class PLICondition(Exception):
    """A PL/I condition (catchable via ON; default action if unhandled)."""
    def __init__(self, name, msg="", qual=None, char="", source=""):
        self.name = name.upper()
        self.qual = qual
        self.msg = msg
        self.char = char          # ONCHAR for CONVERSION
        self.source = source      # ONSOURCE for CONVERSION
        self.code = CONDITION_CODES.get(self.name, 500)
        super().__init__(msg or self.name)


# conditions currently disabled by (NOxxx): prefixes.  SIZE disabled =
# silent truncation; STRINGRANGE disabled = SUBSTR clamps its arguments.
# (SUBSCRIPTRANGE stays always-checked: wild stores are never allowed.)
# Mutated IN PLACE by the interpreter's exec_Prefix - never rebind it.
DISABLED = set()
PREFIXABLE = {"SIZE", "STRINGRANGE", "SUBSCRIPTRANGE", "ZERODIVIDE",
              "FIXEDOVERFLOW", "OVERFLOW", "UNDERFLOW", "CONVERSION",
              "CHECK"}


# ---- non-numeric scalar value types -------------------------------------------

class LabelValue:
    """Runtime value of a label constant / LABEL variable."""
    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return "LABEL(%s)" % self.name


class EventValue:
    """An EVENT variable: completion flag + status, backed by a
    threading.Event for WAIT."""
    def __init__(self):
        self.ev = threading.Event()
        self.status = 0

    @property
    def complete(self):
        return self.ev.is_set()

    def __repr__(self):
        return "EVENT(%s)" % ("complete" if self.complete else "incomplete")


class Pointer:
    """A POINTER value: a reference to an allocated entry (or NULL)."""
    __slots__ = ("target",)

    def __init__(self, target=None):
        self.target = target

    def __eq__(self, other):
        return isinstance(other, Pointer) and self.target is other.target

    def __ne__(self, other):
        return not self.__eq__(other)

    def __hash__(self):
        return id(self.target)

    def __repr__(self):
        return "NULL" if self.target is None else "PTR(%#x)" % id(self.target)


class Area:
    """A logical AREA storage pool: allocations are tracked by identity
    and a leaf-count budget (this interpreter has no byte-addressable
    storage, so AREA size/overflow is approximate, not byte-exact)."""
    def __init__(self, name, capacity=None):
        self.name = name
        self.capacity = capacity     # None = unbounded
        self.used = 0
        self.live = {}               # id(obj) -> size, for FREE/bookkeeping

    def alloc(self, obj, size):
        if self.capacity is not None and self.used + size > self.capacity:
            raise PLICondition("AREA", "AREA %s overflow" % self.name,
                               qual=self.name)
        self.used += size
        self.live[id(obj)] = size

    def free(self, obj):
        size = self.live.pop(id(obj), None)
        if size is not None:
            self.used -= size


class EntryValue:
    """An ENTRY variable's value: a reference to a procedure (or
    SecondaryEntry), usable as a first-class value and called through
    the variable that holds it."""
    __slots__ = ("proc",)

    def __init__(self, proc=None):
        self.proc = proc

    def __eq__(self, other):
        return isinstance(other, EntryValue) and self.proc is other.proc

    def __ne__(self, other):
        return not self.__eq__(other)

    def __hash__(self):
        return id(self.proc)

    def __repr__(self):
        return "ENTRY(%s)" % (self.proc.name if self.proc else "NULL")


# ---- defaults and coercions ---------------------------------------------------

def default_value(decl):
    if decl.base == "FIXED":
        return 0
    if decl.base == "FLOAT":
        return 0.0
    if decl.base == "CHAR":
        return "" if decl.varying else " " * (decl.length or 0)
    if decl.base == "BIT":
        return BitStr("0" * (decl.length or 0))
    if decl.base == "LABEL":
        return None
    if decl.base == "POINTER":
        return Pointer(None)
    if decl.base == "OFFSET":
        return Pointer(None)          # OFFSET's EMPTY is POINTER's NULL
    if decl.base == "AREA":
        return Area("(unnamed)", decl.length if isinstance(decl.length, int)
                    else None)
    if decl.base == "ENTRY":
        return EntryValue(None)
    if decl.base == "COMPLEX":
        return 0j
    if decl.base == "EVENT":
        return EventValue()
    if decl.base == "PIC":
        return (" " * decl.pic.length if decl.pic.is_char
                else decl.pic.edit(0))
    return 0


def to_number(v):
    t = type(v)
    if t is int or t is float:          # fast path (not bool/PicStr/...)
        return v
    if isinstance(v, PicStr):
        return v.num
    if isinstance(v, BitStr):
        return int(v, 2) if v else 0
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float, complex, FixedDec)):
        return v
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return 0
        try:
            return int(s)
        except ValueError:
            try:
                return float(s)
            except ValueError:
                pos = next((i for i, c in enumerate(v)
                            if c not in "0123456789+-.E "), 0)
                c = PLICondition("CONVERSION",
                                 "cannot convert %r to a number" % v,
                                 char=v[pos] if v else "", source=v)
                c.char_pos = pos
                raise c
    raise PLIError("cannot convert %r to a number" % (v,))


def to_string(v):
    if isinstance(v, BitStr):
        return str(v)
    if isinstance(v, str):
        return v
    if isinstance(v, LabelValue):
        return repr(v)
    return format_number(v)


def format_number(v):
    if isinstance(v, FixedDec):
        return str(v)
    if isinstance(v, complex):
        re_s = format_number(v.real)
        im_s = format_number(abs(v.imag))
        return "%s%s%sI" % (re_s, "-" if v.imag < 0 else "+", im_s)
    if isinstance(v, float):
        if v == int(v) and abs(v) < 1e15:
            return str(int(v))
        return repr(v)
    return str(v)


def to_bits(v):
    if isinstance(v, BitStr):
        return v
    if isinstance(v, str):
        if any(c not in "01" for c in v):
            raise PLIError("cannot convert %r to bit" % v)
        return BitStr(v)
    n = to_number(v)
    return BitStr("1") if n != 0 else BitStr("0")


def is_true(v):
    if isinstance(v, BitStr):
        return "1" in v
    if isinstance(v, str):
        return "1" in v and set(v) <= {"0", "1"}
    return to_number(v) != 0


class _Pow10(dict):
    def __missing__(self, p):
        v = self[p] = 10 ** p
        return v


_POW10 = _Pow10()     # 10**p cache for the FIXED(p) SIZE check
_DEC_TEXT = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)\Z")   # 12 / 12.34 / .5


def convert(value, decl):
    """Convert a value to a declared type on assignment."""
    if decl is None:
        return value
    if type(value) is int and decl.base == "FIXED":
        # fast path: integer into FIXED(p[,0]) that fits (same result
        # as the general path below)
        prec = decl.prec
        if not prec:
            return value
        p, q = prec
        if not q and (p is None or (p >= 1 and
                                    -_POW10[p] < value < _POW10[p])):
            return value
    if decl.base == "FIXED":
        n = to_number(value)
        if isinstance(n, complex):
            n = n.real
        p, q = decl.prec if decl.prec else (None, 0)
        if q:
            # exact FIXED DECIMAL(p,q).  Plain decimal TEXT (CHAR source,
            # GET LIST input) is converted exactly, as PL/I does: going
            # through float lost a unit ('19.99' -> 19.98, '0.29' -> 0.28)
            if isinstance(value, str) and \
                    not isinstance(value, (BitStr, PicStr)):
                s = value.strip()
                if _DEC_TEXT.match(s):
                    try:
                        n = FixedDec.from_literal(s)
                    except FixedOverflow:
                        pass            # > 15 digits: float path below
            try:
                if isinstance(n, FixedDec):
                    return n.to_precision(p or 15, q)
                mant = math.trunc(float(n) * 10 ** q)
                return FixedDec(mant, p or 15, q).to_precision(p or 15, q)
            except (SizeError, FixedOverflow) as e:
                if "SIZE" in DISABLED:       # (NOSIZE): silent truncation
                    m = math.trunc(float(n) * 10 ** q)
                    keep = 10 ** (p or 15)
                    m = (abs(m) % keep) * (1 if m >= 0 else -1)
                    return FixedDec(m, p or 15, q)
                raise PLICondition("SIZE", str(e))
        i = int(n)  # PL/I fixed assignment truncates toward zero
        if p is not None and (p < 1 or not -_POW10[p] < i < _POW10[p]) \
                and len(str(abs(i))) > p:
            if "SIZE" in DISABLED:
                keep = 10 ** p
                return (abs(i) % keep) * (1 if i >= 0 else -1)
            raise PLICondition("SIZE", "%r does not fit FIXED(%d)" % (i, p))
        return i
    if decl.base == "FLOAT":
        n = to_number(value)
        return n if isinstance(n, complex) else float(n)
    if decl.base == "COMPLEX":
        n = to_number(value)
        return complex(float(n), 0.0) if not isinstance(n, complex) else n
    if decl.base == "EVENT":
        if not isinstance(value, EventValue):
            raise PLIError("cannot assign %r to an EVENT" % (value,))
        return value
    if decl.base == "CHAR":
        s = to_string(value)
        if decl.length is not None and decl.length != "*":
            if decl.varying:
                return s[:decl.length]
            return s[:decl.length].ljust(decl.length)
        return s
    if decl.base == "BIT":
        b = to_bits(value)
        if decl.length is not None and decl.length != "*":
            return BitStr(b[:decl.length].ljust(decl.length, "0"))
        return b
    if decl.base == "LABEL":
        if value is not None and not isinstance(value, LabelValue):
            raise PLIError("cannot assign %r to a LABEL variable" % (value,))
        return value
    if decl.base in ("POINTER", "OFFSET"):
        if not isinstance(value, Pointer):
            raise PLIError("cannot assign %r to a %s"
                           % (value, decl.base))
        return Pointer(value.target)
    if decl.base == "AREA":
        if not isinstance(value, Area):
            raise PLIError("cannot assign %r to an AREA" % (value,))
        return value
    if decl.base == "ENTRY":
        if not isinstance(value, EntryValue):
            raise PLIError("cannot assign %r to an ENTRY variable"
                           % (value,))
        return EntryValue(value.proc)
    if decl.base == "PIC":
        if decl.pic.is_char:
            checked = decl.pic.validate_char(to_string(value))
            if checked is None:
                raise PLICondition("CONVERSION",
                                   "%r does not match picture %s"
                                   % (value, decl.pic.spec),
                                   source=to_string(value))
            return checked
        try:
            return decl.pic.assign(to_number(value))
        except PictureError as e:
            raise PLICondition("SIZE", str(e))
    return value


def unspec_bits(v):
    """Bit representation of a value (UNSPEC builtin)."""
    if isinstance(v, BitStr):
        return v
    if isinstance(v, Pointer):
        return BitStr(format(id(v.target) & 0xFFFFFFFF, "032b"))
    if isinstance(v, str):
        return BitStr("".join(format(ord(c) & 0xFF, "08b") for c in v))
    if isinstance(v, float):
        raw = struct.unpack(">Q", struct.pack(">d", v))[0]
        return BitStr(format(raw, "064b"))
    if isinstance(v, int):
        return BitStr(format(v & 0xFFFFFFFF, "032b"))
    raise PLIError("UNSPEC: unsupported value %r" % (v,))


def unspec_decode(bits, decl):
    """Inverse of UNSPEC for the pseudo-variable UNSPEC(x) = bits."""
    s = str(bits)
    if decl is None or decl.base == "BIT":
        return BitStr(s)
    if decl.base == "FIXED":
        if not s:
            return 0
        x = int(s, 2)
        if s[0] == "1" and len(s) >= 32:
            x -= 1 << len(s)
        return x
    if decl.base == "FLOAT":
        raw = int(s.ljust(64, "0")[:64], 2)
        return struct.unpack(">d", struct.pack(">Q", raw))[0]
    if decl.base in ("CHAR", "PIC"):
        chars = [chr(int(s[i:i + 8].ljust(8, "0"), 2))
                 for i in range(0, len(s), 8)]
        return "".join(chars)
    raise PLIError("UNSPEC pseudo-variable: unsupported target type")


# ---- operators -----------------------------------------------------------------

def operate(op, left, right, lineno):
    """Binary operator on two SCALAR values.  `lineno` is only used in
    condition messages."""
    tl, tr = type(left), type(right)
    if (tl is int or tl is float) and (tr is int or tr is float):
        # fast path: plain numbers (same results as the general path)
        if op == "PLUS":
            return left + right
        if op == "MINUS":
            return left - right
        if op == "STAR":
            return left * right
        if op in CMP_OPS:
            return B1 if CMP_OPS[op](left, right) else B0
    if op in ("AND", "OR"):
        return bitop(op, left, right)
    if op == "CONCAT":
        if isinstance(left, BitStr) and isinstance(right, BitStr):
            return BitStr(str(left) + str(right))
        return to_string(left) + to_string(right)
    if op in CMP_OPS:
        return compare(op, left, right)
    return arith(op, left, right, lineno)


def arith(op, left, right, lineno):
    """PLUS/MINUS/STAR/SLASH/POW with PL/I condition mapping."""
    a, b = to_number(left), to_number(right)
    # FIXED DECIMAL mixes with float/complex as floating-point
    if isinstance(a, FixedDec) and isinstance(b, (float, complex)):
        a = float(a)
    if isinstance(b, FixedDec) and isinstance(a, (float, complex)):
        b = float(b)
    try:
        if op == "PLUS":
            return a + b
        if op == "MINUS":
            return a - b
        if op == "STAR":
            return a * b
        if op == "SLASH":
            if b == 0:
                raise PLICondition("ZERODIVIDE",
                                   "line %d: division by zero" % lineno)
            r = a / b
            return int(r) if isinstance(a, int) and isinstance(b, int) \
                and a % b == 0 else r
        if op == "POW":
            r = a ** b
            if isinstance(a, int) and isinstance(b, int) and b >= 0:
                return int(r)
            return r
    except FixedOverflow as e:
        raise PLICondition("FIXEDOVERFLOW", "line %d: %s" % (lineno, e))
    except ZeroDivisionError:
        raise PLICondition("ZERODIVIDE",
                           "line %d: division by zero" % lineno)
    raise PLIError("unknown operator %s" % op)


def unary(op, v):
    """MINUS/PLUS/NOT on a scalar value."""
    if op == "MINUS":
        return -to_number(v)
    if op == "PLUS":
        return +to_number(v)
    if op == "NOT":
        b = to_bits(v)
        return BitStr("".join("1" if c == "0" else "0" for c in b)) \
            if b else BitStr("1" if not is_true(v) else "0")
    raise PLIError("unknown unary op %s" % op)


def compare(op, left, right):
    tl, tr = type(left), type(right)
    if (tl is int or tl is float) and (tr is int or tr is float):
        return B1 if CMP_OPS[op](left, right) else B0
    if isinstance(left, Pointer) or isinstance(right, Pointer):
        if op not in ("EQ", "NE"):
            raise PLIError("pointers only compare with = and ^=")
        eq = left == right
        return BitStr("1" if (eq if op == "EQ" else not eq) else "0")
    if isinstance(left, str) and isinstance(right, str) \
            and not isinstance(left, BitStr) and not isinstance(right, BitStr):
        # character comparison: pad shorter with blanks (PL/I rule)
        n = max(len(left), len(right))
        a, b = left.ljust(n), right.ljust(n)
    else:
        try:
            a, b = to_number(left), to_number(right)
        except PLIError:
            a, b = to_string(left), to_string(right)
        if isinstance(a, complex) or isinstance(b, complex):
            if op not in ("EQ", "NE"):
                raise PLIError("COMPLEX values only compare with = / ^=")
            eq = a == b
            return BitStr("1" if (eq if op == "EQ" else not eq) else "0")
    result = {
        "EQ": a == b, "NE": a != b, "LT": a < b,
        "LE": a <= b, "GT": a > b, "GE": a >= b,
    }[op]
    return BitStr("1" if result else "0")


def bitop(op, left, right):
    lb, rb = to_bits(left), to_bits(right)
    n = max(len(lb), len(rb), 1)
    lb, rb = lb.ljust(n, "0"), rb.ljust(n, "0")
    if op == "AND":
        return BitStr("".join("1" if x == "1" and y == "1" else "0"
                              for x, y in zip(lb, rb)))
    return BitStr("".join("1" if x == "1" or y == "1" else "0"
                          for x, y in zip(lb, rb)))
