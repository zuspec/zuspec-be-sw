"""SystemVerilog statements and functions in C.

:class:`StmtEmitter` keeps the control flow of the source: an ``if`` stays an
``if`` and a loop a loop. What a process adds, its waits, is in :mod:`.pform`.

The intermediate form has the names of locals but not the blocks around them.
Where two locals with one name could be mixed up, the program is refused.
"""
import dataclasses as dc
from typing import Dict, FrozenSet, List, Mapping, Optional, Tuple

import zuspec.ir.core as ir

from .expr import ExprEmitter
from .objects import Method, ModuleObjects
from .types import ProcError, Ty, TypeTable, c_ident, const, cut, mask, word
from .widths import Scope, array_of

_AUG = {ir.AugOp.Add: ir.BinOp.Add, ir.AugOp.Sub: ir.BinOp.Sub, ir.AugOp.Mult: ir.BinOp.Mult,
        ir.AugOp.Div: ir.BinOp.Div, ir.AugOp.Mod: ir.BinOp.Mod,
        ir.AugOp.BitAnd: ir.BinOp.BitAnd, ir.AugOp.BitOr: ir.BinOp.BitOr,
        ir.AugOp.BitXor: ir.BinOp.BitXor, ir.AugOp.LShift: ir.BinOp.LShift,
        ir.AugOp.RShift: ir.BinOp.RShift}
_LOOPS = (ir.StmtFor, ir.StmtWhile)
SELECTS = (ir.ExprSubscript, ir.ExprPartSelect)


def children(node) -> list:
    """The expressions and statements directly in ``node``."""
    out = []
    for f in dc.fields(node):
        v = getattr(node, f.name)
        for x in v if isinstance(v, (list, tuple)) else (v,):
            if isinstance(x, (ir.Expr, ir.Stmt)) or type(x).__name__ == "ExprStructField":
                out.append(x)
    return out


def walk(node):
    yield node
    for c in children(node):
        yield from walk(c)


def waits(stmts) -> bool:
    return any(isinstance(n, ir.ExprAwait) for s in stmts for n in walk(s))


def _leaves(stmts) -> bool:
    """Whether a loop with the body ``stmts`` has a way out in its body."""
    for s in stmts:
        if isinstance(s, (ir.StmtBreak, ir.StmtReturn)):
            return True
        inner = [c for c in children(s) if isinstance(c, ir.Stmt)]
        if isinstance(s, _LOOPS):
            if any(isinstance(n, ir.StmtReturn) for c in inner for n in walk(c)):
                return True
        elif _leaves(inner):
            return True
    return False


def forever(s) -> bool:
    return isinstance(s, ir.StmtWhile) and isinstance(s.test, ir.ExprConstant) and bool(s.test.value)


def port_call(e) -> Optional[Tuple[str, str, List[ir.Expr]]]:
    """``x.get(v)`` as ("x", "get", [v]); None for anything else."""
    if isinstance(e, ir.ExprAwait):
        e = e.value
    if not isinstance(e, ir.ExprCall) or not isinstance(e.func, ir.ExprAttribute):
        return None
    h = e.func.value
    if not isinstance(h, ir.ExprHierarchical) or len(h.elements) != 1:
        return None
    return h.elements[0].name, e.func.attr, list(e.args)


def ports_of(types: TypeTable, comp: ir.DataTypeComponent, channels: Mapping) -> Dict[str, tuple]:
    """{port: ("get" or "put", its channel)} for a module; ``channels`` has the
    channel at each port, a class with the ``item`` type."""
    ports = {}
    for ep in comp.api_endpoints:
        way = {"fw_get_if": "get", "fw_put_if": "put"}.get(ep.api)
        if way is None:
            raise ProcError(f"port '{ep.name}' is a {ep.api}", ep.loc)
        ch = channels.get(ep.name)
        if ch is None:
            raise ProcError(f"no channel for port '{ep.name}'", ep.loc)
        if types.ty(ep.api_params["T"]) != ch.item:
            raise ProcError(f"port '{ep.name}' and its channel have different items", ep.loc)
        ports[ep.name] = (way, ch)
    return ports


def inputs_of(types: TypeTable, comp: ir.DataTypeComponent, base: str = "") -> Dict[str, Tuple[Ty, str]]:
    """The plain inputs of a module, name: (type, C text): members ``in_<name>`` of
    ``base``. The user sets them before the first call, and they keep their value."""
    inputs = {}
    for f in comp.fields:
        if not isinstance(f, ir.FieldInOut) or f.is_out or f.is_inout:
            raise ProcError(f"'{f.name}' of '{comp.name}': only plain inputs are supported", f.loc)
        inputs[f.name] = (types.ty(f.datatype), f"{base}in_{c_ident(f.name)}")
    return inputs


class Functions:
    """The functions of one module as static C functions, made on first use.
    ``prefix`` keeps them apart from those of other modules, ``objects`` are
    those that the module calls, in its functions or elsewhere."""

    def __init__(self, types: TypeTable, funcs=(), prefix: str = "fn",
                 objects: Optional[ModuleObjects] = None):
        self.types, self.prefix = types, prefix
        self.objects = objects or ModuleObjects()
        self._funcs = {f.name: f for f in funcs}
        self._done: Dict[str, Optional[str]] = {}

    @staticmethod
    def _name(e: ir.ExprCall) -> Optional[str]:
        return getattr(e.func, "name", None)

    def type(self, e: ir.ExprCall) -> Optional[Ty]:
        f = self._funcs.get(self._name(e))
        if f is None:
            raise ProcError(f"a call of '{self._name(e) or type(e.func).__name__}', "
                            "which is not a function of this module")
        return self.types.ty(f.returns)

    def call(self, e: ir.ExprCall, em: ExprEmitter) -> str:
        f = self._funcs[self._name(e)]
        self._make(f)
        params = f.args.args
        if len(e.args) != len(params) or getattr(e, "keywords", None):
            raise ProcError(f"'{f.name}' has {len(params)} arguments, called with {len(e.args)}")
        args = [em.assign(a, self.types.ty(p.datatype)) for a, p in zip(e.args, params)]
        return f"{self._c_name(f)}({', '.join(args)})"

    def calls_object(self, node) -> bool:
        """Whether ``node`` calls an object, itself or in a function."""
        todo, seen = [node], set()
        while todo:
            for x in walk(todo.pop()):
                if not isinstance(x, ir.ExprCall):
                    continue
                pc = port_call(x)
                if pc and pc[0] in self.objects:
                    return True
                name = self._name(x)
                if name in self._funcs and name not in seen:
                    seen.add(name)
                    todo += self._funcs[name].body
        return False

    def _c_name(self, f) -> str:
        return f"{self.prefix}_{c_ident(f.name)}"

    def _make(self, f) -> None:
        if f.name in self._done:
            if self._done[f.name] is None:
                raise ProcError(f"function '{f.name}' calls itself")
            return
        self._done[f.name] = None
        ret = self.types.ty(f.returns)
        body = StmtEmitter(self.types, self, "v_", ret)
        params = []
        for p in f.args.args:
            t = self.types.ty(p.datatype)
            body.declare(p.arg, t, param=True)
            params.append(f"{self.types.store(t)} v_{c_ident(p.arg)}")
        if not _returns(f.body):
            raise ProcError(f"function '{f.name}' can end without a return",
                            getattr(f, "loc", None))
        body.block(f.body)
        self._done[f.name] = "\n".join(
            [f"static inline {self.types.store(ret)} {self._c_name(f)}"
             f"({', '.join(params) or 'void'}) {{",
             *(f"    {d}" for d in body.declarations(" = {0}")), *body.lines, "}\n"])
        # Functions it calls were finished first: put it after them.
        self._done[f.name] = self._done.pop(f.name)

    def text(self) -> str:
        return "\n".join(t for t in self._done.values() if t)


def _returns(stmts) -> bool:
    """Whether every way through ``stmts`` ends in a return."""
    for s in stmts:
        if isinstance(s, ir.StmtReturn) or forever(s) and not _leaves(s.body):
            return True
        if isinstance(s, ir.StmtIf) and _returns(s.body) and _returns(s.orelse):
            return True
    return False


class StmtEmitter(Scope):
    """Statements as C lines. It is also the scope of their expressions.

    ``prefix`` stands before each local: ``l->`` for a process, whose locals
    live in its frame. ``returns`` is the type of a function, None for a
    process."""

    def __init__(self, types: TypeTable, functions: Functions, prefix: str,
                 returns: Optional[Ty] = None):
        super().__init__(types)
        self.functions, self.prefix, self.returns = functions, prefix, returns
        self.em = ExprEmitter(self)
        self.lines: List[str] = []
        self.locals: List[Tuple[Ty, str]] = []
        self._c_names = set()
        #: One dict for each statement list around the current place. A name
        #: maps to None where it could mean one of two locals.
        self._names: List[Dict[str, Optional[Tuple[Ty, str]]]] = [{}]
        self._depth = 0
        self.objects = functions.objects
        self._temporaries = 0
        #: The plain inputs of the module (``inputs_of``), below all locals.
        self.inputs: Dict[str, Tuple[Ty, str]] = {}

    # ---- the scope

    def lookup(self, name):
        for d in reversed(self._names):
            if name in d:
                if d[name] is None:
                    raise ProcError(f"'{name}' is declared more than once here: "
                                    "give each its own name")
                return d[name]
        return self.inputs.get(name)

    def call_type(self, e):
        pc = port_call(e)
        if pc and pc[0] in self.objects:
            m = self.objects.method(*pc)
            if m.returns is None:
                raise ProcError(f"'{m.name}' has no result")
            return m.returns
        if pc:
            return self.channel_type(*pc)
        return self.functions.type(e)

    def call_text(self, e, emitter):
        pc = port_call(e)
        if pc and pc[0] in self.objects:
            w = self.call_type(e).width
            m = self.objects.method(*pc)
            call = m.call([emitter.assign(a, t) for a, t in zip(pc[2], m.args)])
            return cut(f"(({word(w)}){call})", w, w)
        if pc:
            return self.channel_text(*pc)
        return self.functions.call(e, emitter)

    def channel_type(self, port: str, method: str, args: List[ir.Expr]) -> Ty:
        raise ProcError("a channel call inside an expression")

    def channel_text(self, port: str, method: str, args: List[ir.Expr]) -> str:
        """The C text of a call that ``channel_type`` knows."""
        raise NotImplementedError

    def temporary(self, ty: Ty) -> str:
        """The name of a new local, for ``lookup``; not one of the source."""
        self._temporaries += 1
        name = f"<t{self._temporaries}>"
        self.declare(name, ty)
        return name

    # ---- calls of objects as statements

    def object_call(self, s: ir.StmtExpr, m: Method, args: List[ir.Expr]) -> None:
        if m.returns is not None:
            self.out(f"(void){self.em.scope.call_text(s.expr, self.em)};")
            return
        # A task goes on after a wait with the values from before it.
        names = [self.temporary(t) if out or m.is_task else None for t, out in zip(m.args, m.out)]
        texts = []
        for a, t, out, n in zip(args, m.args, m.out, names):
            texts.append(self.lookup(n)[1] if n else self.em.assign(a, t))
            if n and not out:
                self.out(f"{texts[-1]} = {self.em.assign(a, t)};")
        if m.is_task:
            self.object_wait(m, texts)
        else:
            self.out(f"{m.call(texts)};")
        for a, out, n in zip(args, m.out, names):
            if out:
                self.assign(a, ir.ExprRefLocal(name=n))

    def object_wait(self, m: Method, args: List[str]) -> None:
        """The call of a task, up to its end."""
        raise ProcError(f"'{m.name}' is a task: it can wait, which only a P-form process can")

    def declare(self, name: str, ty: Ty, param: bool = False) -> None:
        c = c_ident(name)
        while c in self._c_names:
            c += "_"
        self._c_names.add(c)
        self._names[-1][name] = (ty, self.prefix + c)
        if not param:
            self.locals.append((ty, c))

    def declarations(self, init: str = "") -> List[str]:
        """The locals, for a function (with ``init``) or a frame."""
        p = self.prefix if init else ""
        return [f"{self.types.declare(t, p + c)}{init};" for t, c in self.locals]

    # ---- statements

    def out(self, text: str) -> None:
        self.lines.append("    " * (self._depth + 1) + text)

    def block(self, stmts) -> None:
        """A statement list, with its own locals."""
        self._names.append({})
        self.list(stmts)
        self._names.pop()

    def list(self, stmts, top: bool = False) -> None:
        for i, s in enumerate(stmts):
            try:
                loop_var = None
                if isinstance(s, ir.StmtAnnAssign):
                    self._decl(s, stmts[i + 1:], top)
                elif isinstance(s, ir.StmtFor) and i and _decl_of(stmts[i - 1], s.target):
                    loop_var = s.target.name
                    self.stmt(s)
                else:
                    self.stmt(s)
                if loop_var and self._shadows:
                    self._names[-1][loop_var] = None
            except ProcError as err:
                if err.loc is None:
                    err.loc = getattr(s, "loc", None)
                raise

    _shadows = False

    def _decl(self, s: ir.StmtAnnAssign, rest, top: bool) -> None:
        name = s.target.name
        ty = self.types.variable(s.ir_type, name)
        if ty.count and (not top or s.value is not None):
            raise ProcError(f"array '{name}': only a register without an initial value is supported")
        # The blocks are gone, so where this local ends is not known, except
        # for a loop variable declared in its loop.
        self._shadows = any(name in d for d in self._names)
        if self._shadows and not (rest and isinstance(rest[0], ir.StmtFor)
                                  and _decl_of(s, rest[0].target)):
            raise ProcError(f"'{name}' is declared more than once here: give each its own name")
        # The initial value may use an outer local of the same name.
        value = None if s.value is None else self.em.assign(s.value, ty)
        self.declare(name, ty)
        if value is not None:
            self.out(f"{self.lookup(name)[1]} = {value};")
        elif not top:
            # What it has from the last time depends on its lifetime (static
            # or automatic), which is not in the IR: it must not be read.
            whole = frozenset(f.name for f in self.types.structs[ty.struct].fields) \
                if ty.struct else frozenset([""])
            _Given(name, whole, self.objects).flow(rest, frozenset())

    def stmt(self, s: ir.Stmt) -> None:
        if isinstance(s, ir.StmtAssign):
            if s.pragmas.get("nonblocking"):
                raise ProcError("a nonblocking assignment is not supported here")
            if len(s.targets) != 1:
                raise ProcError("an assignment to more than one target")
            self.assign(s.targets[0], s.value)
        elif isinstance(s, ir.StmtAugAssign):
            if s.op not in _AUG:
                raise ProcError(f"assignment operator {s.op.name} is not supported")
            self.assign(s.target, ir.ExprBin(lhs=s.target, op=_AUG[s.op], rhs=s.value, loc=s.loc))
        elif isinstance(s, ir.StmtIf):
            self.out(f"if ({self.em.true(s.test)}) {{")
            self._nest(s.body)
            if s.orelse:
                self.out("} else {")
                self._nest(s.orelse)
            self.out("}")
        elif isinstance(s, ir.StmtWhile):
            self._no_else(s)
            if forever(s) and not _leaves(s.body) and not waits(s.body):
                raise ProcError("a loop without an end and without a wait")
            self.out(f"while ({self.em.true(s.test)}) {{")
            after = self.loop(s)
            self._nest(s.body)
            self.out("}")
            if after:
                self.out(after)
        elif isinstance(s, ir.StmtFor):
            self._for(s)
        elif isinstance(s, ir.StmtBreak):
            self.out("break;")
        elif isinstance(s, ir.StmtContinue):
            self.out("continue;")
        elif isinstance(s, ir.StmtReturn):
            if self.returns is None or s.value is None:
                raise ProcError("a return without a function or without a value")
            self.out(f"return {self.em.assign(s.value, self.returns)};")
        elif isinstance(s, ir.StmtPass):
            pass
        elif isinstance(s, ir.StmtExpr) and port_call(s.expr):
            pc = port_call(s.expr)
            if pc[0] in self.objects:
                self.object_call(s, self.objects.method(*pc), pc[2])
            else:
                self.channel_call(*pc)
        else:
            what = s.expr if isinstance(s, ir.StmtExpr) else s
            raise ProcError(f"statement {type(what).__name__} is not supported")

    def loop(self, s: ir.Stmt) -> Optional[str]:
        """Called at each loop, for a ``while`` as its body begins. May add
        lines there, and returns a line for the place after the loop."""

    def channel_call(self, port: str, method: str, args: List[ir.Expr]) -> None:
        raise ProcError("a channel call outside a process")

    def _nest(self, stmts) -> None:
        self._depth += 1
        self.block(stmts)
        self._depth -= 1

    @staticmethod
    def _no_else(s) -> None:
        if s.orelse:
            raise ProcError("an else of a loop is not supported")

    def _for(self, s: ir.StmtFor) -> None:
        self._no_else(s)
        it = s.iter
        if not (isinstance(it, ir.ExprCall) and getattr(it.func, "name", None) == "range"
                and len(it.args) == 3 and isinstance(it.args[2], ir.ExprConstant)
                and it.args[2].value and isinstance(s.target, ir.ExprRefLocal)):
            raise ProcError("a for loop that is not 'v in range(first, stop, constant)'")
        first, stop, k = it.args[0], it.args[1], int(it.args[2].value)
        op = ir.CmpOp.Lt if k > 0 else ir.CmpOp.Gt
        # zuspec-fe-sv has 'v <= b' as a stop at b + 1, which wraps when b is
        # the largest value. 'v < b + 1' in the source looks the same here,
        # and differs only for that b.
        if isinstance(stop, ir.ExprBin) and isinstance(stop.rhs, ir.ExprConstant) \
                and not stop.rhs.width and stop.rhs.value == 1 \
                and stop.op is (ir.BinOp.Add if k > 0 else ir.BinOp.Sub):
            stop, op = stop.lhs, ir.CmpOp.LtE if k > 0 else ir.CmpOp.GtE
        v, loc = s.target, s.loc
        test = ir.ExprCompare(left=v, ops=[op], comparators=[stop], loc=loc)
        step = ir.ExprBin(lhs=v, op=ir.BinOp.Add if k > 0 else ir.BinOp.Sub,
                          rhs=ir.ExprConstant(value=abs(k), loc=loc), loc=loc)
        ty, c = self._path(v)
        self.loop(s)
        self.out(f"for ({c} = {self.em.assign(first, ty)}; {self.em.true(test)}; "
                 f"{c} = {self.em.assign(step, ty)}) {{")
        self._nest(s.body)
        self.out("}")

    # ---- targets

    def _path(self, e: ir.Expr) -> Tuple[Ty, str]:
        """A local or a field of one, as a C lvalue."""
        if isinstance(e, ir.ExprRefLocal):
            known = self.lookup(e.name)
            if known is None:
                raise ProcError(f"unknown name '{e.name}'", e.loc)
            if known is self.inputs.get(e.name):
                raise ProcError(f"an assignment to the input '{e.name}'", e.loc)
            if known[0].count:
                raise ProcError(f"an assignment to the whole array '{e.name}'", e.loc)
            return known
        if isinstance(e, ir.ExprSubscript) and array_of(e, self) is not None:
            t, c = array_of(e, self)
            n, inside = self.index(e.slice, t.count)
            if not inside:
                raise ProcError(f"an assignment to '{e.value.name}' whose index can be outside "
                                f"its {t.count} elements: cast it to a narrower width", e.loc)
            return t.element, f"{c}[{n}]"
        if isinstance(e, ir.ExprAttribute):
            t, c = self._path(e.value)
            f = self.types.structs[t.struct].field(e.attr) if t.struct else None
            if f is None:
                raise ProcError(f"no struct field '{e.attr}' here", e.loc)
            return f.ty, f"{c}.{f.c_name}"
        raise ProcError(f"an assignment to {type(e).__name__} is not supported here", e.loc)

    def index(self, e: ir.Expr, count: int) -> Tuple[str, bool]:
        """The index of a written element (see ``ExprEmitter.index``)."""
        return self.em.index(e, count)

    def assign(self, to: ir.Expr, value: ir.Expr) -> None:
        if not isinstance(to, SELECTS) or (isinstance(to, ir.ExprSubscript)
                                           and array_of(to, self) is not None):
            t, c = self._path(to)
            self.out(f"{c} = {self.em.assign(value, t)};")
            return
        t, c = self._path(to.value)
        if t.struct:
            raise ProcError("an assignment to bits of a struct: name the field", to.loc)
        one = isinstance(to, ir.ExprSubscript)
        if one and isinstance(to.slice, ir.ExprSlice):
            raise ProcError("an assignment to a slice is not supported", to.loc)
        width, base = (1, to.slice) if one else (to.width, to.base)
        W = max(t.width, width)
        w, n = word(W), 64 if W <= 64 else 128
        self.out(f"{c} = zsp_ins{n}({c}, {self.em.position(base)}, {const(mask(width), W)}, "
                 f"({w}){self.em.assign(value, Ty(width))}, {const(mask(t.width), W)});")


def _decl_of(s, target) -> bool:
    return isinstance(s, ir.StmtAnnAssign) and s.value is not None \
        and isinstance(target, ir.ExprRefLocal) and s.target.name == target.name


class _Given:
    """Refuses a read of a local before it has a value. ``whole`` are the
    fields of the local (one, without a name, for a plain value)."""

    def __init__(self, name: str, whole: FrozenSet[str], objects: ModuleObjects):
        self.name, self.whole, self.objects = name, whole, objects

    def _is(self, e) -> bool:
        return isinstance(e, ir.ExprRefLocal) and e.name == self.name

    def read(self, e, have) -> None:
        if self._is(e):
            if have < self.whole:
                raise ProcError(f"'{self.name}' may be read before it has a value: declare it "
                                "at the top of the process, or give it a value first", e.loc)
        elif isinstance(e, ir.ExprAttribute) and self._is(e.value) and e.attr in have:
            pass
        else:
            for c in children(e):
                self.read(c, have)

    def write(self, to, have):
        if self._is(to):
            return self.whole
        if isinstance(to, ir.ExprAttribute) and self._is(to.value):
            return have | {to.attr}
        self.read(to, have)
        return have

    def flow(self, stmts, have):
        """What has a value after ``stmts``; None if their end is not reached."""
        for s in stmts:
            if isinstance(s, ir.StmtAssign):
                self.read(s.value, have)
                for t in s.targets:
                    have = self.write(t, have)
            elif isinstance(s, ir.StmtAnnAssign):
                if s.value is not None:
                    self.read(s.value, have)
                if s.target.name == self.name:
                    return self.whole       # another local: checked by itself
            elif isinstance(s, ir.StmtIf):
                self.read(s.test, have)
                a, b = self.flow(s.body, have), self.flow(s.orelse, have)
                if a is None and b is None:
                    return None
                have = b if a is None else a if b is None else a & b
            elif isinstance(s, ir.StmtWhile):
                self.read(s.test, have)
                self.flow(s.body, have)
            elif isinstance(s, ir.StmtFor):
                self.read(s.iter, have)
                have = self.write(s.target, have)
                self.flow(s.body, have)
            elif isinstance(s, ir.StmtExpr) and port_call(s.expr) \
                    and port_call(s.expr)[1] == "get" and port_call(s.expr)[0] not in self.objects:
                for a in port_call(s.expr)[2]:
                    have = self.write(a, have)
            elif isinstance(s, ir.StmtExpr) and port_call(s.expr) \
                    and port_call(s.expr)[0] in self.objects:
                pc = port_call(s.expr)
                args = list(zip(pc[2], self.objects.outputs(pc)))
                for a, out in args:
                    if not out:
                        self.read(a, have)
                for a, out in args:
                    if out:
                        have = self.write(a, have)
            else:
                self.read(s, have)
                if isinstance(s, (ir.StmtBreak, ir.StmtContinue, ir.StmtReturn)):
                    return None
        return have
