"""Whether what a G-form module does can depend on *when* items and room arrive.

It cannot, if both of these hold:

1. **No test for absence.** ``has`` and ``room`` only ever make a guard true, never
   false, and no body reads them. An item that has arrived stays until this module pops
   it, so an action that is ready stays ready until this module does something.
2. **Two actions that can both be ready do not touch the same thing**: neither writes a
   register, or uses up an item or a place, that the other reads or writes. Then
   it does not matter which comes first, or whether they come in one clock. Excepted are two
   that wait for the same items and places: they always fire in one clock.

So any two orders come to the same state, with the same items on each channel.
"Can both be ready" is decided on a truth table of the conditions in the guards. A
condition may be true or false in any state, but for this: a value equals only one
constant, and the one-bit registers have only the values the actions can give them after
a reset (``bon`` is set only while ``run`` is, say).

The answer errs on one side: a module that passes does not depend on time, and one that
does not pass may still not.
"""
import dataclasses as dc
import enum
from typing import Dict, List, Optional, Sequence, Set, Tuple

import zuspec.ir.core as ir

from .stmts import port_call, walk

MAX_CONDITIONS = 20         # a truth table has 2**20 bits

_EQ = {ir.BinOp.Eq: True, ir.BinOp.NotEq: False, ir.CmpOp.Eq: True, ir.CmpOp.NotEq: False}
_AND = (ir.BoolOp.And, ir.BinOp.And, ir.BinOp.BitAnd)
_OR = (ir.BoolOp.Or, ir.BinOp.Or, ir.BinOp.BitOr)


def _key(x):
    """The same for two expressions that differ only in their positions."""
    if isinstance(x, (list, tuple)):
        return tuple(map(_key, x))
    if dc.is_dataclass(x) and not isinstance(x, enum.Enum):
        return (type(x).__name__, *(_key(getattr(x, f.name)) for f in dc.fields(x) if f.name != "loc"))
    return x if isinstance(x, (int, str, enum.Enum, type(None))) else repr(x)


def _value(e) -> Optional[int]:
    """The value of a constant expression; None for anything else."""
    v = None
    if isinstance(e, ir.ExprConstant) and isinstance(e.value, int):
        v = int(e.value)
    elif isinstance(e, ir.ExprCast) and isinstance(e.target_type, ir.DataTypeInt):
        v, t = _value(e.value), e.target_type
        if v is not None:
            v = None if t.bits < 1 else v & (1 << t.bits) - 1
        if v is not None and t.signed and v >> t.bits - 1:
            v -= 1 << t.bits
    elif isinstance(e, ir.ExprBin) and e.op is ir.BinOp.Add:
        a, b = _value(e.lhs), _value(e.rhs)
        v = a + b if a is not None and b is not None else None
    return v if v is not None and abs(v) < 1 << 31 else None


def _signed(e) -> Optional[int]:
    """The width of a constant that is cast to a signed type; None for any other."""
    t = e.target_type if isinstance(e, ir.ExprCast) else None
    return t.bits if isinstance(t, ir.DataTypeInt) and t.signed else None


def _exclude(c: tuple, d: tuple) -> bool:
    """Whether two conditions "equal" are never true together. A negative constant (3'(4) of an `int` is -4) may equal the
    same item as a positive one of another type, so then the types must be the same."""
    return c[1] == d[1] and c[2] != d[2] and (min(c[2], d[2]) >= 0 or c[3] == d[3] is not None)


def _constant(e) -> Optional[int]:
    """The value of a constant that is not negative; None for anything else."""
    v = _value(e)
    return v if v is not None and v >= 0 else None


def _available(e) -> Optional[Tuple[str, str]]:
    """(port, "has" or "room") if ``e`` asks for it."""
    pc = port_call(e) if isinstance(e, ir.ExprCall) else None
    return pc[:2] if pc and pc[1] in ("has", "room") else None


def _root(e):
    while not isinstance(e, ir.ExprRefLocal):
        e = getattr(e, "value", None)
        if e is None:
            return None
    return e.name


class _Action:
    """The guard as a formula of conditions, and what the action reads and writes."""

    def __init__(self, s: ir.StmtIf, bits: Set[str], regs: Set[str]):
        self.name, self.loc, self.body = str(s.pragmas["fw_action"]), s.loc, s.body
        self.bits = bits
        self.absent = None                      # an expression that tests for absence
        self.guard = self._formula(s.test, True)
        self.reads: Set[str] = set()
        self.writes: Set[str] = set()
        for x in walk(s):
            if isinstance(x, ir.ExprRefLocal) and x.name in regs:
                self.reads.add(x.name)
            elif isinstance(x, ir.StmtAssign) and x.pragmas.get("nonblocking"):
                self.writes |= {_root(t) for t in x.targets}
            pc = port_call(x) if isinstance(x, ir.ExprCall) else None
            if pc:
                (self.writes if pc[1] in ("load", "pop") else self.reads).add(
                    f"the {'room' if pc[1] in ('load', 'room') else 'items'} of {pc[0]}")
        for b in s.body:
            for x in walk(b):
                if _available(x):
                    self.absent = self.absent or x

    def _formula(self, e, up: bool):
        """``up``: more availability can only help."""
        go = self._formula
        if isinstance(e, ir.ExprBool) and e.op in _AND + _OR:
            return ("and" if e.op in _AND else "or", *(go(v, up) for v in e.values))
        if isinstance(e, ir.ExprBin) and (e.op in (ir.BinOp.And, ir.BinOp.Or) or e.op in _AND + _OR
                                          and self._one_bit(e.lhs) and self._one_bit(e.rhs)):
            return ("and" if e.op in _AND else "or", go(e.lhs, up), go(e.rhs, up))
        if isinstance(e, ir.ExprUnary) and e.op is ir.UnaryOp.Not:
            return ("not", go(e.operand, not up))
        c = _constant(e)
        if c is not None:
            return ("and",) if c else ("or",)
        a = _available(e)
        if a:
            if not up:
                self.absent = self.absent or e
            return ("is", ("available", *a))
        for x in walk(e):
            if _available(x):
                self.absent = self.absent or x
        if isinstance(e, ir.ExprRefLocal) and e.name in self.bits:
            return ("is", ("bit", e.name))
        cmp = None
        if isinstance(e, ir.ExprBin):
            cmp = e.lhs, e.op, e.rhs
        elif isinstance(e, ir.ExprCompare) and len(e.ops) == 1:
            cmp = e.left, e.ops[0], e.comparators[0]
        if cmp and cmp[1] in _EQ:
            for x, y in (cmp[0], cmp[2]), (cmp[2], cmp[0]):
                c = _value(y)
                if c is not None:
                    f = ("is", ("equal", _key(x), c, _signed(y)))
                    return f if _EQ[cmp[1]] else ("not", f)
        return ("is", ("other", _key(e)))

    def _one_bit(self, e) -> bool:
        return bool(_available(e)) or isinstance(e, (ir.ExprBool, ir.ExprCompare)) \
            or isinstance(e, ir.ExprUnary) and e.op is ir.UnaryOp.Not \
            or isinstance(e, ir.ExprRefLocal) and e.name in self.bits \
            or isinstance(e, ir.ExprBin) and (e.op in _EQ or e.op in _AND + _OR and self._one_bit(e.lhs)
                                              and self._one_bit(e.rhs))


def _conditions(f) -> List[tuple]:
    return [f[1]] if f[0] == "is" else [c for g in f[1:] for c in _conditions(g)]


def _effect(stmts, reg: str, reset: bool = False) -> Set[Optional[int]]:
    """The values a one-bit register can have after ``stmts``; None: that of before."""
    can: Set[Optional[int]] = {None}
    for s in stmts:
        for x in walk(s):
            if not isinstance(x, ir.StmtAssign) or not (reset or x.pragmas.get("nonblocking")):
                continue
            for t in x.targets:
                if _root(t) != reg:
                    continue
                c = _constant(x.value) if isinstance(t, ir.ExprRefLocal) else None
                new = {c} if c in (0, 1) else {0, 1}
                can = new if x is s and isinstance(t, ir.ExprRefLocal) else can | new
    return can


class _Table:
    """Sets of cases, as numbers with a bit for each case: a case says of each condition if it is true."""

    def __init__(self, conditions: Sequence[tuple]):
        self.at = {c: i for i, c in enumerate(conditions)}
        self.all = (1 << (1 << len(conditions))) - 1
        self.true = []
        for i in range(len(conditions)):
            half = 1 << i
            self.true.append(self.all // ((1 << 2 * half) - 1) * (((1 << half) - 1) << half))

    def cases(self, f) -> int:
        if f[0] == "is":
            return self.true[self.at[f[1]]]
        if f[0] == "not":
            return self.all & ~self.cases(f[1])
        r = self.all if f[0] == "and" else 0
        for g in f[1:]:
            r = r & self.cases(g) if f[0] == "and" else r | self.cases(g)
        return r

    def forget(self, s: int, c: tuple) -> int:
        """The cases of ``s``, and those that differ from one only in ``c``."""
        i = self.at[c]
        return s | (s & self.true[i]) >> (1 << i) | (s & ~self.true[i]) << (1 << i)

    def give(self, s: int, bit: str, values: Set[Optional[int]]) -> int:
        """``s`` after the register got one of the values."""
        c = ("bit", bit)
        free, one, r = self.forget(s, c), self.true[self.at[c]], 0
        for v in values:
            r |= s if v is None else free & one if v else free & ~one
        return r


def _reached(t: _Table, possible: int, actions: Sequence[_Action], ready: Sequence[int], reset_body) -> int:
    """The cases that the one-bit registers allow, after a reset and any clocks."""
    bits = [c[1] for c in t.at if c[0] == "bit"]
    others = [c for c in t.at if c[0] != "bit"]
    now = possible
    for b in bits:
        e = _effect(reset_body, b, reset=True)
        now = t.give(now, b, {0, 1} if None in e else e)
    effects = [{b: e for b in bits if (e := _effect(a.body, b)) != {None}} for a in actions]

    def clock(cases: int, k: int, given: Dict[str, Set[Optional[int]]]) -> int:
        """After a clock in which action ``k`` and later ones may fire."""
        if not cases:
            return 0
        if k == len(actions):
            for b, e in given.items():
                cases = t.give(cases, b, e)
            for c in others:
                cases = t.forget(cases, c)
            return cases
        both = {b: given.get(b, set()) | effects[k].get(b, set()) for b in {**given, **effects[k]}}
        return clock(cases & ~ready[k], k + 1, given) | clock(cases & ready[k], k + 1, both)

    while True:
        new = now | clock(now, 0, {}) & possible
        if new == now:
            return now
        now = new


def depends_on_time(actions: Sequence[ir.StmtIf], reset_body, regs: Set[str],
                    bits: Set[str]) -> Optional[Tuple[str, object]]:
    """Why the result may depend on time, and where; None if it does not.
    ``regs``: the registers of the module; ``bits``: those of one bit."""
    acts = [_Action(s, bits, regs) for s in actions]
    for a in acts:
        if a.absent is not None:
            port, what = _available(a.absent)
            return (f"action '{a.name}' asks for '{port}.{what}' other than to wait for it, so it can do "
                    "something else while that is absent", a.absent.loc or a.loc)
    pairs = []
    for i, a in enumerate(acts):
        for b in acts[i + 1:]:
            shared = a.writes & (b.reads | b.writes) | b.writes & a.reads
            if shared:
                pairs.append((a, b, sorted(shared)))
    if not pairs:
        return None
    conditions = list(dict.fromkeys(c for a in acts for c in _conditions(a.guard)))
    if len(conditions) > MAX_CONDITIONS:
        return (f"its guards have {len(conditions)} conditions, more than the {MAX_CONDITIONS} for which it can "
                "be decided that no two actions get in each other's way", acts[0].loc)
    t = _Table(conditions)
    possible = t.all
    equal = [c for c in conditions if c[0] == "equal"]
    for i, c in enumerate(equal):
        for d in equal[i + 1:]:
            if _exclude(c, d):
                possible &= ~(t.true[t.at[c]] & t.true[t.at[d]])
    ready = {a.name: t.cases(a.guard) for a in acts}
    reached = _reached(t, possible, acts, [ready[a.name] for a in acts], reset_body)

    def ever(s: int) -> int:
        """The cases that become one of ``s`` when items and places come or are missing."""
        for c in conditions:
            if c[0] == "available":
                s = t.forget(s, c)
        return s
    for a, b, shared in pairs:
        x, y = ready[a.name], ready[b.name]
        if ever(x) & ever(y) & ever(x ^ y) & reached:
            return (f"actions '{a.name}' and '{b.name}' can both be ready, not always in the same clock, and "
                    f"share {', '.join(shared)}: which comes first can change the result", b.loc)
    return None
