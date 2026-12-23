"""The SystemVerilog type of an expression (IEEE 1800-2017, 11.6 and 11.8).

The intermediate form has no widths on expressions. :func:`selfdet` gives the
*self-determined* type: the one an expression has by itself, before what it is
assigned to or combined with widens it.
"""
from typing import Optional, Tuple

import zuspec.ir.core as ir
from zuspec.ir.core.expr import ExprIfExp

from .types import BIT, ProcError, Ty, TypeTable

ARITH = frozenset((ir.BinOp.Add, ir.BinOp.Sub, ir.BinOp.Mult, ir.BinOp.Div, ir.BinOp.Mod,
                   ir.BinOp.BitAnd, ir.BinOp.BitOr, ir.BinOp.BitXor))
SHIFT = frozenset((ir.BinOp.LShift, ir.BinOp.RShift))
#: ir-core has two classes of this name; zuspec-fe-sv makes the one that
#: ``zuspec.ir.core`` does not export.
IF_EXP = (ir.ExprIfExp, ExprIfExp)
REDUCE = frozenset((ir.UnaryOp.AndReduce, ir.UnaryOp.OrReduce, ir.UnaryOp.XorReduce))


class Scope:
    """What the names in an expression stand for. A process gives its own."""

    def __init__(self, types: TypeTable):
        self.types = types

    def lookup(self, name: str) -> Optional[Tuple[Ty, str]]:
        """The type and the C text of a name, None when unknown."""
        return None

    def call_type(self, e: ir.ExprCall) -> Optional[Ty]:
        """The type a call returns, None for a call that is not known."""
        return None

    def call_text(self, e: ir.ExprCall, emitter) -> str:
        """The C text of a call that :meth:`call_type` knows: a C struct, or
        a value masked to the width of its type."""
        raise NotImplementedError


def common(a: Ty, b: Ty) -> Ty:
    """The type two operands are brought to."""
    return Ty(max(a.width, b.width), a.signed and b.signed)


def selfdet(e: ir.Expr, scope: Scope) -> Ty:
    """The self-determined type of ``e``."""
    try:
        return _selfdet(e, scope)
    except ProcError as err:
        if err.loc is None:
            err.loc = getattr(e, "loc", None)
        raise


def pair(a: ir.Expr, b: ir.Expr, scope: Scope) -> Tuple[Ty, Ty]:
    """The types of two operands of which one may be a struct literal, which
    has the type of the other."""
    if isinstance(a, ir.ExprStructLiteral):
        tb = selfdet(b, scope)
        return tb, tb
    ta = selfdet(a, scope)
    return ta, ta if isinstance(b, ir.ExprStructLiteral) else selfdet(b, scope)


def array_of(e: ir.ExprSubscript, scope: Scope):
    """The type and the C text of the array that ``e`` takes an element of, or
    None if ``e`` takes a bit."""
    known = scope.lookup(e.value.name) if isinstance(e.value, ir.ExprRefLocal) else None
    if known is None or not known[0].count:
        return None
    if isinstance(e.slice, ir.ExprSlice):
        raise ProcError(f"a slice of array '{e.value.name}' is not supported")
    return known


def constant_type(e: ir.ExprConstant) -> Ty:
    if not isinstance(e.value, int):
        raise ProcError(f"constant {e.value!r} is not an integer")
    if e.width:
        return Ty(e.width, bool(e.signed))
    signed = e.signed is not False
    v = int(e.value)
    need = (v if v >= 0 else ~v).bit_length() + (signed or v < 0)
    return Ty(max(32, need), signed)


def _selfdet(e: ir.Expr, scope: Scope) -> Ty:
    if isinstance(e, ir.ExprConstant):
        return constant_type(e)
    if isinstance(e, ir.ExprRefLocal):
        known = scope.lookup(e.name)
        if known is None:
            raise ProcError(f"unknown name '{e.name}'")
        if known[0].count:
            raise ProcError(f"array '{e.name}' is used as a whole: only an element of it can be")
        return known[0]
    if isinstance(e, ir.ExprAttribute):
        base = selfdet(e.value, scope)
        f = base.struct and scope.types.structs[base.struct].field(e.attr)
        if not f:
            raise ProcError(f"no struct field '{e.attr}' here")
        return f.ty
    if isinstance(e, ir.ExprBin):
        if e.op in ARITH:
            return common(selfdet(e.lhs, scope), selfdet(e.rhs, scope))
        if e.op in SHIFT:
            selfdet(e.rhs, scope)
            t = selfdet(e.lhs, scope)
            return Ty(t.width, t.signed)
        raise ProcError(f"operator {e.op.name} is not supported")
    if isinstance(e, ir.ExprUnary):
        t = selfdet(e.operand, scope)
        return BIT if e.op is ir.UnaryOp.Not or e.op in REDUCE else Ty(t.width, t.signed)
    if isinstance(e, ir.ExprBool):
        for v in e.values:
            selfdet(v, scope)
        return BIT
    if isinstance(e, ir.ExprCompare):
        if len(e.comparators) != 1:
            raise ProcError("a chain of comparisons is not supported")
        pair(e.left, e.comparators[0], scope)
        return BIT
    if isinstance(e, IF_EXP):
        selfdet(e.test, scope)
        a, b = pair(e.body, e.orelse, scope)
        return a if a.struct and a == b else common(a, b)
    if isinstance(e, ir.ExprConcat):
        return Ty(sum(selfdet(v, scope).width for v in e.values))
    if isinstance(e, ir.ExprReplicate):
        return Ty(e.count * selfdet(e.value, scope).width)
    if isinstance(e, ir.ExprSubscript):
        a = array_of(e, scope)
        if a is not None:
            selfdet(e.slice, scope)
            return a[0].element
        selfdet(e.value, scope)
        if isinstance(e.slice, ir.ExprSlice):
            raise ProcError("a slice is not supported: expected a part select")
        selfdet(e.slice, scope)
        return BIT
    if isinstance(e, ir.ExprPartSelect):
        selfdet(e.value, scope)
        selfdet(e.base, scope)
        return Ty(e.width)
    if isinstance(e, ir.ExprCast):
        t = scope.types.ty(e.target_type)
        if not isinstance(e.value, ir.ExprStructLiteral):
            selfdet(e.value, scope)
        return t
    if isinstance(e, ir.ExprStructLiteral):
        raise ProcError("the type of this struct literal is not known here")
    if isinstance(e, ir.ExprCall):
        t = scope.call_type(e)
        if t is None:
            raise ProcError("a call that is not supported here")
        return t
    raise ProcError(f"expression {type(e).__name__} is not supported")
