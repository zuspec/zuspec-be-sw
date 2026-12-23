"""SystemVerilog expressions in C, with exact widths up to 128 bits.

Every C expression made here has the type ``word(W)`` and a value masked to
its ``W`` bits, or is a C struct. ``W`` and ``S`` are the width and sign of the
whole expression a part is in; they reach the operands SystemVerilog calls
context-determined, so that each leaf is widened before anything is computed.

A division by zero gives 0, a shift by the width or more gives 0, and a select
reads 0 for bits outside its operand: C leaves the first two undefined.
"""
from typing import Tuple

import zuspec.ir.core as ir

from .types import ProcError, Ty, const, cut, mask, word
from .widths import IF_EXP, SHIFT, Scope, array_of, constant_type, pair, selfdet

#: Functions the expressions call; once in each C file, before them.
PRELUDE = """\
#include <stdint.h>
#ifndef ZSP_PROC_EXPR_H
#define ZSP_PROC_EXPR_H
typedef unsigned __int128 zsp_u128_t;
#define ZSP_PROC_EXPR(N, T) \\
static inline T zsp_shl##N(T a, uint64_t n) { return n < N ? a << n : 0; } \\
static inline T zsp_shr##N(T a, uint64_t n) { return n < N ? a >> n : 0; } \\
/* a from bit n, which may be below 0 */ \\
static inline T zsp_sel##N(T a, int64_t n) { \\
    return n >= 0 ? zsp_shr##N(a, (uint64_t)n) : zsp_shl##N(a, -(uint64_t)n); } \\
/* a with the bits m from bit n replaced by v; what falls outside all is dropped */ \\
static inline T zsp_ins##N(T a, int64_t n, T m, T v, T all) { \\
    m = zsp_sel##N(m, n < -N ? N : n > N ? -N : -n); \\
    v = zsp_sel##N(v, n < -N ? N : n > N ? -N : -n); \\
    return ((a & ~m) | v) & all; } \\
static inline T zsp_div##N(T a, T b) { return b ? a / b : 0; } \\
static inline T zsp_mod##N(T a, T b) { return b ? a % b : 0; } \\
/* s: the sign bit; the result is not masked */ \\
static inline T zsp_sdiv##N(T a, T b, T s) { \\
    T m = s | (s - 1), x = a & s ? -a & m : a, y = b & s ? -b & m : b; \\
    T q = y ? x / y : 0; \\
    return (a ^ b) & s ? -q : q; } \\
static inline T zsp_smod##N(T a, T b, T s) { \\
    T m = s | (s - 1), x = a & s ? -a & m : a, y = b & s ? -b & m : b; \\
    T r = y ? x % y : 0; \\
    return a & s ? -r : r; }
ZSP_PROC_EXPR(64, uint64_t)
ZSP_PROC_EXPR(128, zsp_u128_t)
/* a shift amount of more than 64 bits */
static inline uint64_t zsp_amount(zsp_u128_t n) { return n >> 64 ? UINT64_MAX : (uint64_t)n; }
static inline uint64_t zsp_fold(zsp_u128_t a) { return (uint64_t)(a >> 64) ^ (uint64_t)a; }
#endif
"""

_C_OP = {ir.BinOp.Add: "+", ir.BinOp.Sub: "-", ir.BinOp.Mult: "*",
         ir.BinOp.BitAnd: "&", ir.BinOp.BitOr: "|", ir.BinOp.BitXor: "^"}
_C_CMP = {ir.CmpOp.Eq: "==", ir.CmpOp.NotEq: "!=", ir.CmpOp.CaseEq: "==",
          ir.CmpOp.CaseNotEq: "!=", ir.CmpOp.Lt: "<", ir.CmpOp.LtE: "<=",
          ir.CmpOp.Gt: ">", ir.CmpOp.GtE: ">="}
_ORDERED = frozenset((ir.CmpOp.Lt, ir.CmpOp.LtE, ir.CmpOp.Gt, ir.CmpOp.GtE))


def _bits(width: int) -> int:
    return 64 if width <= 64 else 128


class ExprEmitter:
    """Expressions as C text, with the names of ``scope``."""

    def __init__(self, scope: Scope):
        self.scope = scope
        self.types = scope.types

    # ---- for statements

    def assign(self, e: ir.Expr, to: Ty) -> str:
        """``e`` as assigned to a target of type ``to``: a C struct, or a
        value masked to the target's width."""
        try:
            return self._struct(e, to) if to.struct else self._fit(e, to.width)
        except ProcError as err:
            raise self._at(err, e)

    def true(self, e: ir.Expr) -> str:
        """A C condition for ``e != 0``."""
        t = selfdet(e, self.scope)
        text = self.emit(e, t.width, t.signed)
        return text if t.width == 1 else f"({text} != 0)"

    # ---- values

    def emit(self, e: ir.Expr, W: int, S: bool) -> str:
        """The value of ``e`` in an expression of ``W`` bits and sign ``S``."""
        try:
            return self._emit(e, W, S)
        except ProcError as err:
            raise self._at(err, e)

    @staticmethod
    def _at(err: ProcError, e: ir.Expr) -> ProcError:
        if err.loc is None:
            err.loc = getattr(e, "loc", None)
        return err

    def own(self, e: ir.Expr) -> Tuple[str, Ty]:
        """A self-determined operand: its packed value and its type."""
        t = selfdet(e, self.scope)
        return self.emit(e, t.width, t.signed), t

    def _fit(self, e: ir.Expr, width: int) -> str:
        """``e`` assigned to ``width`` bits."""
        t = selfdet(e, self.scope)
        W = max(t.width, width)
        if isinstance(e, ir.ExprConstant) and W > width:
            return const(int(e.value), width)
        text = self.emit(e, W, t.signed)
        if W > width:
            text = cut(text, width, W)
        return text if word(W) == word(width) else f"(({word(width)}){text})"

    def extend(self, text: str, t: Ty, W: int, S: bool) -> str:
        """``text``, a value of type ``t`` in any C type, brought to ``W``
        bits; the sign is copied only if the whole expression is signed."""
        text = f"(({word(W)}){text})"
        if W == t.width or not (S and t.signed):
            return text
        top = const(1 << (t.width - 1), W)
        return cut(f"(({text} ^ {top}) - {top})", W, W)

    def _emit(self, e: ir.Expr, W: int, S: bool) -> str:
        w = word(W)
        if isinstance(e, ir.ExprConstant):
            t = constant_type(e)
            v = int(e.value) & mask(t.width)
            if S and t.signed and v >> (t.width - 1):
                v -= 1 << t.width
            return const(v, W)
        if isinstance(e, ir.ExprBin):
            return self._bin(e, W, S)
        if isinstance(e, ir.ExprUnary) and e.op in (ir.UnaryOp.UAdd, ir.UnaryOp.USub,
                                                    ir.UnaryOp.Invert):
            a = self.emit(e.operand, W, S)
            if e.op is ir.UnaryOp.UAdd:
                return a
            return cut(f"(-{a})" if e.op is ir.UnaryOp.USub else f"(~{a})", W, W)
        t = selfdet(e, self.scope)
        if t.struct:
            return self.extend(self.types.pack(t, self._struct(e, t)), t, W, S)
        if isinstance(e, IF_EXP):
            return (f"({self.true(e.test)} ? {self._branch(e.body, e.orelse, W, S)}"
                    f" : {self._branch(e.orelse, e.body, W, S)})")
        if isinstance(e, ir.ExprPartSelect):
            return f"(({w}){self._select(e.value, e.base, e.width)})"
        if isinstance(e, ir.ExprSubscript) and array_of(e, self.scope) is None:
            return f"(({w}){self._select(e.value, e.slice, 1)})"
        return self.extend(self._leaf(e, t), t, W, S)

    def _branch(self, e: ir.Expr, other: ir.Expr, W: int, S: bool) -> str:
        if not isinstance(e, ir.ExprStructLiteral):
            return self.emit(e, W, S)
        t = selfdet(other, self.scope)
        return self.extend(self._packed_literal(e, t), t, W, S)

    def _packed_literal(self, e: ir.ExprStructLiteral, t: Ty) -> str:
        if not t.struct:
            raise ProcError("a struct literal where a plain value is expected")
        return self.types.pack(t, self._struct(e, t))

    def _bin(self, e: ir.ExprBin, W: int, S: bool) -> str:
        a = self.emit(e.lhs, W, S)
        if e.op in SHIFT:
            left = e.op is ir.BinOp.LShift
            if isinstance(e.rhs, ir.ExprConstant):
                n = int(e.rhs.value) & mask(constant_type(e.rhs).width)
                if n >= W:
                    return const(0, W)
                text = f"({a} {'<<' if left else '>>'} {n})"
            else:
                n, t = self.own(e.rhs)
                if t.width > 64:
                    n = f"zsp_amount({n})"
                text = f"zsp_{'shl' if left else 'shr'}{_bits(W)}({a}, {n})"
            return cut(text, W, W) if left else text
        b = self.emit(e.rhs, W, S)
        if e.op in (ir.BinOp.Div, ir.BinOp.Mod):
            f = "div" if e.op is ir.BinOp.Div else "mod"
            if not S:
                return f"zsp_{f}{_bits(W)}({a}, {b})"
            return cut(f"zsp_s{f}{_bits(W)}({a}, {b}, {const(1 << (W - 1), W)})", W, W)
        op = _C_OP.get(e.op)
        if op is None:
            raise ProcError(f"operator {e.op.name} is not supported")
        text = f"({a} {op} {b})"
        return text if op in "&|^" else cut(text, W, W)

    def _select(self, value: ir.Expr, base: ir.Expr, width: int) -> str:
        """``width`` bits of ``value`` from bit ``base``, bits outside it 0."""
        a, t = self.own(value)
        # The operand's C type has to hold the result, too.
        W = max(t.width, width)
        if word(W) != word(t.width):
            a = f"(({word(W)}){a})"
        if isinstance(base, ir.ExprConstant):
            n = int(base.value)
            if n >= t.width or n <= -width:
                return const(0, W)
            a = f"({a} >> {n})" if n > 0 else f"({a} << {-n})" if n < 0 else a
            return a if n >= 0 and t.width - n <= width else cut(a, width, W)
        n = self.position(base)
        return cut(f"zsp_sel{_bits(W)}({a}, {n})", width, W)

    def position(self, base: ir.Expr) -> str:
        """The bit position ``base`` of a select, as an ``int64_t``."""
        n, tn = self.own(base)
        if tn.width > 64:
            raise ProcError(f"a select at a position of {tn.width} bits is not supported")
        # x[b -: w] starts at b - (w - 1), which an unsigned type of 32 bits
        # or more cannot tell from a large position: read it as signed.
        return "(int64_t)" + self.extend(n, Ty(tn.width, tn.signed or tn.width >= 32), 64, True)

    def index(self, e: ir.Expr, count: int) -> Tuple[str, bool]:
        """The index ``e`` into ``count`` elements as an unsigned number, and
        whether it is always inside. A negative one is far outside."""
        n, t = self.own(e)
        if isinstance(e, ir.ExprConstant):
            return n, 0 <= int(e.value) < count
        if t.width > 64:
            raise ProcError(f"an index of {t.width} bits is not supported")
        if not t.signed and 1 << t.width <= count:
            return n, True
        return "(uint64_t)" + self.extend(n, t, 64, t.signed), False

    def _element(self, e: ir.ExprSubscript, t: Ty) -> str:
        """An element of an array; outside the array it is 0, as in SystemVerilog."""
        ty, a = array_of(e, self.scope)
        n, inside = self.index(e.slice, ty.count)
        if inside:
            return f"{a}[{n}]"
        zero = f"({self.types.store(t)}){{0}}" if t.struct else "0"
        return f"({n} < {ty.count}u ? {a}[{n}] : {zero})"

    def _leaf(self, e: ir.Expr, t: Ty) -> str:
        """An expression that nothing around it widens: its value, masked to
        the width of its own type ``t``."""
        if isinstance(e, ir.ExprRefLocal):
            return self.scope.lookup(e.name)[1]
        if isinstance(e, ir.ExprSubscript):
            return self._element(e, t)
        if isinstance(e, ir.ExprAttribute):
            tb = selfdet(e.value, self.scope)
            return f"{self._struct(e.value, tb)}.{self._field(tb, e.attr).c_name}"
        if isinstance(e, ir.ExprUnary):
            return self._reduce(e)
        if isinstance(e, ir.ExprBool):
            op = " && " if e.op is ir.BoolOp.And else " || "
            return "(" + op.join(self.true(v) for v in e.values) + ")"
        if isinstance(e, ir.ExprCompare):
            return self._compare(e)
        if isinstance(e, ir.ExprConcat):
            return self._concat(e, t.width)
        if isinstance(e, ir.ExprReplicate):
            a, ta = self.own(e.value)
            if t.width == 0:
                raise ProcError("a replication of no bits")
            ones = sum(1 << (i * ta.width) for i in range(e.count))
            return f"(({word(t.width)}){a} * {const(ones, t.width)})"
        if isinstance(e, ir.ExprCast):
            if isinstance(e.value, ir.ExprStructLiteral):
                raise ProcError("a struct literal where a plain value is expected")
            # Like an assignment: the cast widens what is computed in it, as
            # Verilator, slang and Yosys do. signed'(x) has x's own width.
            return self._fit(e.value, t.width)
        if isinstance(e, ir.ExprCall):
            return self.scope.call_text(e, self)
        raise ProcError(f"expression {type(e).__name__} is not supported")

    def _reduce(self, e: ir.ExprUnary) -> str:
        a, t = self.own(e.operand)
        if e.op is ir.UnaryOp.Not:
            return f"({a} == 0)"
        if e.op is ir.UnaryOp.OrReduce:
            return f"({a} != 0)"
        if e.op is ir.UnaryOp.AndReduce:
            return f"({a} == {const(-1, t.width)})"
        if e.op is not ir.UnaryOp.XorReduce:
            raise ProcError(f"operator {e.op.name} is not supported")
        if t.width > 64:    # the parity of a number is that of its halves' xor
            return f"__builtin_parityll(zsp_fold({a}))"
        return f"__builtin_parityll({a})"

    def _compare(self, e: ir.ExprCompare) -> str:
        left, op, right = e.left, e.ops[0], e.comparators[0]
        if op not in _C_CMP:
            raise ProcError(f"comparison {op.name} is not supported")
        ta, tb = pair(left, right, self.scope)
        W, S = max(ta.width, tb.width), ta.signed and tb.signed
        a, b = self._branch(left, right, W, S), self._branch(right, left, W, S)
        if S and op in _ORDERED:    # signed order is unsigned order from the least value
            top = const(1 << (W - 1), W)
            a, b = f"({a} ^ {top})", f"({b} ^ {top})"
        return f"({a} {_C_CMP[op]} {b})"

    def _concat(self, e: ir.ExprConcat, width: int) -> str:
        w, low, parts = word(width), width, []
        for v in e.values:
            t = selfdet(v, self.scope)
            low -= t.width
            if t.width:
                a = f"({w}){self.emit(v, t.width, t.signed)}"
                parts.append(f"({a} << {low})" if low else a)
        if not parts:
            raise ProcError("a concatenation of no bits")
        return "(" + " | ".join(parts) + ")"

    # ---- structs

    def _field(self, t: Ty, name: str):
        f = self.types.structs[t.struct].field(name) if t.struct else None
        if f is None:
            raise ProcError(f"no struct field '{name}' here")
        return f

    def _struct(self, e: ir.Expr, to: Ty) -> str:
        """``e`` as the C struct ``to``."""
        if isinstance(e, ir.ExprStructLiteral):
            return self._literal(e, to)
        if isinstance(e, ir.ExprCast) and isinstance(e.value, ir.ExprStructLiteral):
            t = selfdet(e, self.scope)
            if t == to:
                return self.assign(e.value, to)
        elif isinstance(e, IF_EXP) and to in pair(e.body, e.orelse, self.scope):
            return (f"({self.true(e.test)} ? {self.assign(e.body, to)}"
                    f" : {self.assign(e.orelse, to)})")
        t = selfdet(e, self.scope)
        if t != to:
            return self.types.unpack(to, self._fit(e, to.width))
        if isinstance(e, ir.ExprCast):
            if selfdet(e.value, self.scope) == to:
                return self._struct(e.value, to)
            return self.types.unpack(to, self._fit(e.value, to.width))
        return self._leaf(e, t)

    def _literal(self, e: ir.ExprStructLiteral, to: Ty) -> str:
        s = self.types.structs[to.struct]
        given = {f.name: f.value for f in e.fields}
        for name in given:
            self._field(to, name)
        out = []
        for f in s.fields:
            v = given.get(f.name, e.default)
            if v is None:
                raise ProcError(f"no value for field '{f.name}' of '{s.name}'")
            if f.ty.struct and f.name not in given:
                # Slang and Yosys give it to each member of the inner struct,
                # Verilator to the inner struct as a whole.
                if not (isinstance(v, ir.ExprConstant) and v.value == 0):
                    raise ProcError(f"a default other than 0 for the struct field '{f.name}'")
                text = self._literal(ir.ExprStructLiteral(default=v), f.ty)
            else:
                text = self.assign(v, f.ty)
            out.append(f".{f.c_name} = {text}")
        return f"(({s.c_name}){{ {', '.join(out)} }})"
