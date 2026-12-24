"""P-form processes as C coroutines on ``zuspec-rt-core``.

A process waits only in ``x.get(v)`` and ``x.put(e)``. It becomes one C
function that is a ``switch`` over the place it goes on from, with a ``case``
label at each wait. C allows such a label inside a loop or an ``if``, so the
control flow is that of the source. All locals live in the frame.

It can also wait in a task of an object outside the module (:mod:`.objects`):
the thread is then called again until the task says that it is over.

A plain input of the module is a constant, such as a number that tells several
copies of it apart: the member ``in_<name>`` of ``<process>_ports_t``, which the
user sets before the process starts. It must not change after that, in the RTL
either: nothing here checks it.

A channel is a ring that holds as many items as the buffers of the ``rv_if``
do, or more. Order and contents are those of the RTL; time is not modelled. A
macro ``ZSP_ON_PUSH(channel, item)``, two pointers, defined before the text
sees every item that enters a channel.

An innermost ``while`` loop that waits is also written as a loop without waits
(a run): it goes round as often as there are items and places for, whatever
way each round takes, and at most until the loop's own test ends it. The rest,
and every round that may have to wait, goes the way with waits. As each
channel has one producer and one consumer, and a process sees a channel only
through ``get`` and ``put``, contents and order do not depend on this, nor on
how many items a channel holds. ``PformProgram.loops`` says for each such loop
whether it has a run, and why not.
"""
import dataclasses as dc
from collections import Counter
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

import zuspec.ir.core as ir

from .expr import PRELUDE
from .objects import Objects
from .stmts import Functions, StmtEmitter, children, forever, inputs_of, port_call, ports_of, waits, walk
from .types import ProcError, Ty, TypeTable, c_ident

HEAD = """\
#include <stdarg.h>
#include <string.h>
#include "zsp_timebase.h"
#ifndef ZSP_ON_PUSH
#define ZSP_ON_PUSH(channel, item) ((void)0)
#endif
"""

_CHANNEL = """\
/* {cap} item(s), of one producer and one consumer */
typedef struct {{
    {item} q[{cap}];
    uint32_t r, w, n;           /* read and write place, number of items */
    zsp_thread_t *getter, *putter;  /* the thread that waits on each side */
}} {name};
/* items from q[r] on, and places from q[w] on, that lie side by side */
static inline uint32_t {name}_items(const {name} *c) {{
    return c->n < {cap} - c->r ? c->n : {cap} - c->r;
}}
static inline uint32_t {name}_places(const {name} *c) {{
    return {cap} - c->n < {cap} - c->w ? {cap} - c->n : {cap} - c->w;
}}
/* k items, side by side from q[w] on, are there now */
static inline void {name}_pushed(zsp_timebase_t *tb, {name} *c, uint32_t k) {{
    zsp_thread_t *t = c->getter;
    c->w = c->w + k == {cap} ? 0 : c->w + k;
    c->n += k;
    if (t && k) {{ c->getter = 0; zsp_timebase_schedule(tb, t); }}
}}
/* k items, side by side from q[r] on, are no longer needed */
static inline void {name}_popped(zsp_timebase_t *tb, {name} *c, uint32_t k) {{
    zsp_thread_t *t = c->putter;
    c->r = c->r + k == {cap} ? 0 : c->r + k;
    c->n -= k;
    if (t && k) {{ c->putter = 0; zsp_timebase_schedule(tb, t); }}
}}
static inline void {name}_push(zsp_timebase_t *tb, {name} *c) {{
    ZSP_ON_PUSH(c, &c->q[c->w]);
    {name}_pushed(tb, c, 1);
}}
static inline void {name}_pop(zsp_timebase_t *tb, {name} *c) {{
    {name}_popped(tb, c, 1);
}}
"""

# The frames of rt-core are aligned to 8 bytes, a 128-bit value needs 16.
_PROCESS = """\
typedef struct {{
{ports}
}} {name}_ports_t;
typedef struct {{
    const {name}_ports_t *io;
{locals}
}} {name}_frame_t;
{runs}/* argument at creation: const {name}_ports_t * */
zsp_frame_t *{name}(zsp_timebase_t *tb, zsp_thread_t *thread, int idx, va_list *args) {{
    zsp_frame_t *ret = thread->leaf;
    if (!idx) ret = zsp_timebase_alloc_frame(thread, sizeof({name}_frame_t) + 15, {name});
    {name}_frame_t *l = ({name}_frame_t *)
        (((uintptr_t)zsp_frame_locals(ret, char) + 15) & ~(uintptr_t)15);
    switch (idx) {{
    case 0:
    memset(l, 0, sizeof(*l));
    l->io = va_arg(*args, const {name}_ports_t *);
    ret->idx = 1;
    return ret;
    case 1:;
{body}
    }}
    return zsp_timebase_return(thread, 0);
}}
"""

# One round is certain when n > 0; the caller has seen the loop's test hold.
_RUN = """\
/* the loop at {where}, as often as no wait is possible: 0 not at all,
   1 go on with its test, 2 it is left by a break */
static int {name}({params}) {{
    uint32_t n = UINT32_MAX, k;
    int left = 0;
{ports}
    if (!n) return 0;
{load}
    do {{
{body}
    }} while (--n && {test});
{store}
{commit}
    return 1 + left;
}}
"""


@dc.dataclass(frozen=True)
class Channel:
    """The C type of a channel: its item, how many it holds, its name."""
    item: Ty
    capacity: int
    c_name: str


@dc.dataclass(frozen=True)
class Loop:
    """An innermost loop that waits. ``why``: the reason why it has no run,
    None if it has one."""
    process: str
    loc: Any
    why: Optional[str]

    def __str__(self):
        at = f"{self.loc.file}:{self.loc.line}: " if self.loc else ""
        return f"{at}{self.process}: " + (f"beat by beat: {self.why}" if self.why else "in runs")


def _stmts(s) -> list:
    return [c for c in children(s) if isinstance(c, ir.Stmt)]


def _innermost(stmts):
    """The loops that wait and have no loop in them that does."""
    for s in stmts:
        inner = list(_innermost(_stmts(s)))
        yield from inner
        if isinstance(s, (ir.StmtWhile, ir.StmtFor)) and not inner and waits([s]):
            yield s


def _uses(stmts, objects=()) -> Counter:
    """How often one pass of ``stmts`` uses each port at most. No loop in it
    waits. ``objects`` are names in calls that are no ports."""
    n = Counter()
    for s in stmts:
        if isinstance(s, ir.StmtIf):
            n += _uses(s.body, objects) | _uses(s.orelse, objects)
        elif isinstance(s, ir.StmtExpr) and port_call(s.expr) and port_call(s.expr)[0] not in objects:
            n[port_call(s.expr)[0]] += 1
    return n


def beat_ports(comp: ir.DataTypeComponent) -> Set[str]:
    """The ports used in the innermost loops of a P-form module, except in a
    ``while (1)`` around the whole: those where a channel with room for many
    items lets a run be long."""
    return {p for b in comp.proc_blocks for s in _innermost(b.body) if not forever(s)
            for p in _uses(s.body, [o.name for o in comp.shared_objects])}


def _channel(ports, port, method, args) -> Channel:
    """The channel of a ``get`` or ``put``, or the refusal."""
    if port not in ports:
        raise ProcError(f"'{port}' is not a port of this process")
    allowed, ch = ports[port]
    if method != allowed or len(args) != 1:
        raise ProcError(f"'{port}.{method}' with {len(args)} argument(s): this port has "
                        f"only {allowed}(item)")
    return ch


class _Run(StmtEmitter):
    """The body of a loop, without waits, on copies of the locals."""

    def __init__(self, process: "_Process"):
        super().__init__(process.types, process.functions, "v_")
        self.ports = process.ports
        self.inputs = process.inputs
        # The names as they are at the loop: C names come out as in the process.
        self._names = [{n: v and (v[0], "v_" + v[1][len(process.prefix):]) for n, v in d.items()}
                       for d in process._names]
        self._c_names = set(process._c_names)
        self._outer = {v[1]: v[0] for d in self._names for v in d.values() if v}
        self.used: Set[str] = set()
        self.written: Set[str] = set()
        self._item = None
        self._loops = 0
        self.breaks = False         # whether a break leaves the loop itself
        self._depth = 1

    def lookup(self, name):
        if name == "<item>":
            return self._item
        v = super().lookup(name)
        if v and v[1] in self._outer:
            self.used.add(v[1])
        return v

    def _path(self, e):
        root = e
        while isinstance(root, ir.ExprAttribute):
            root = root.value
        if isinstance(root, ir.ExprRefLocal):
            v = self.lookup(root.name)
            if v and v[1] in self._outer:
                self.written.add(v[1])
        return super()._path(e)

    def stmt(self, s):
        if isinstance(s, ir.StmtBreak) and not self._loops:
            self.breaks = True
            self.out("left = 1;")
        loop = isinstance(s, (ir.StmtWhile, ir.StmtFor))
        self._loops += loop
        super().stmt(s)
        self._loops -= loop

    def channel_call(self, port, method, args):
        ch, p = _channel(self.ports, port, method, args), c_ident(port)
        if method == "get":
            self._item = (ch.item, self.place(p))
            self.assign(args[0], ir.ExprRefLocal(name="<item>"))
        else:
            self.out(f"{self.place(p)} = {self.em.assign(args[0], ch.item)};")
            self.out(f"ZSP_ON_PUSH(c_{p}, &{self.place(p)});")
        self.out(f"k_{p}++;")

    # What depends on the kind of channel and on who calls the process.

    def place(self, p: str) -> str:
        """The next item or place of port ``p``."""
        return f"q_{p}[k_{p}]"

    def params(self, frame: str, ports) -> str:
        return f"zsp_timebase_t *tb, {frame} *l"

    def open(self, p: str, get: bool, ch) -> List[str]:
        return [f"{ch.c_name} *c_{p} = l->io->{p};",
                f"{self.types.store(ch.item)} *restrict q_{p} = &c_{p}->q[c_{p}->{'r' if get else 'w'}];"]

    def close(self, p: str, get: bool, ch) -> str:
        return f"{ch.c_name}_{'popped' if get else 'pushed'}(tb, c_{p}, k_{p});"

    def text(self, name: str, frame: str, s: ir.StmtWhile, uses: Mapping[str, int]) -> str:
        test = self.em.true(s.test)
        self.block(s.body)
        ports, commit = [], []
        for port, n in uses.items():
            way, ch = self.ports[port]
            p, get = c_ident(port), way == "get"
            ports += [*self.open(p, get, ch),
                      f"uint32_t k_{p} = 0;",
                      f"k = {ch.c_name}_{'items' if get else 'places'}(c_{p}){f' / {n}' if n > 1 else ''};",
                      "if (k < n) n = k;"]
            commit.append(self.close(p, get, ch))
        load = [f"{self.types.store(self._outer[c])} {c} = l->{c[2:]};" for c in sorted(self.used)]
        load += self.declarations(" = {0}")
        lines = lambda x: "\n".join("    " + v for v in x)
        return _RUN.format(
            name=name, params=self.params(frame, uses), where=f"line {s.loc.line}" if s.loc else "an unknown line",
            ports=lines(ports), load=lines(load), body="\n".join(self.lines), test=test,
            store=lines(f"l->{c[2:]} = {c};" for c in sorted(self.written)), commit=lines(commit))


class _Process(StmtEmitter):
    RUN = _Run
    FRAME = "_frame_t"          # of the struct with the locals, after the name

    def __init__(self, name: str, types: TypeTable, functions: Functions,
                 ports: Mapping[str, Tuple[str, Channel]]):
        super().__init__(types, functions, "l->")
        self.name = name
        self.runs: List[str] = []
        self.loops: List[Loop] = []
        self.ports = ports          # port: ("get" or "put", its channel)
        self.places = 1
        self._object_state: Optional[str] = None
        self._item = None

    def lookup(self, name):
        # "<item>": the item a get takes, as the value of an assignment
        return self._item if name == "<item>" else super().lookup(name)

    def loop(self, s):
        if not waits(s.body) or any(True for _ in _innermost(s.body)):
            return None
        uses = _uses(s.body, self.objects)
        # With room for 2 or 3 rounds a run costs more than it saves (measured).
        small = [p for p, n in uses.items() if p in self.ports and self.ports[p][1].capacity < 4 * n]
        why = None
        if isinstance(s, ir.StmtFor):
            why = "it is a for loop, only while loops become runs"
        elif any(isinstance(x, ir.ExprAwait) and port_call(x)[0] in self.objects
                 for b in s.body for x in walk(b)):
            why = "it can wait in a task of an object"
        elif small:
            why = ", ".join(f"the channel at '{p}' has no room for four rounds" for p in small)
        self.loops.append(Loop(self.name, s.loc, why))
        if why:
            return None
        name = f"{self.name}_run{len(self.runs)}"
        run = self.RUN(self)
        self.runs.append(run.text(name, self.name + self.FRAME, s, uses))
        call = self.run_call(name, uses)
        self._depth += 1
        if run.breaks:
            self.out(f"switch ({call}) {{ case 1: continue; case 2: goto {name}_left; }}")
        else:
            self.out(f"if ({call}) continue;")
        self._depth -= 1
        return f"{name}_left:;" if run.breaks else None

    def run_call(self, name: str, ports) -> str:
        return f"{name}(tb, l)"

    def to_put(self, e, item: Ty) -> str:
        """What a put sends, as C for the place after its wait. It depends on
        locals only, and they do not change in the wait: it is computed there,
        straight into the channel. What an object gives can change."""
        if self.functions.calls_object(e):
            t = self.temporary(item)
            self.out(f"{self.lookup(t)[1]} = {self.em.assign(e, item)};")
            return self.lookup(t)[1]
        return self.em.assign(e, item)

    def object_wait(self, m, args):
        self.out(f"{self.object_state} = 0;")
        self.wait_until(m.call(args, self.object_state), m.name)

    @property
    def object_state(self) -> str:
        """One local for all tasks: only one is under way."""
        if self._object_state is None:
            self._object_state = self.lookup(self.temporary(Ty(64)))[1]
        return self._object_state

    def wait_until(self, test: str, what: str) -> None:
        """Calls ``test`` in every turn of the thread until it holds."""
        self.places += 1
        self.out(f"ret->idx = {self.places}; /* {what} */ /* fall through */")
        self.out(f"case {self.places}:")
        self.out(f"if (!{test}) return ret;")

    def channel_call(self, port, method, args):
        ch = _channel(self.ports, port, method, args)
        c = f"l->io->{c_ident(port)}"
        get = method == "get"
        if get:
            self._item = (ch.item, f"{c}->q[{c}->r]")
        else:
            value = self.to_put(args[0], ch.item)
        self.places += 1
        self.out(f"ret->idx = {self.places}; /* {port}.{method} */ /* fall through */")
        self.out(f"case {self.places}:")
        self.out(f"if ({c}->n == {0 if get else ch.capacity}) {{ {c}->{method}ter = thread; "
                 "thread->flags |= ZSP_THREAD_FLAGS_BLOCKED; return ret; }")
        if get:
            self.assign(args[0], ir.ExprRefLocal(name="<item>"))
            self.out(f"{ch.c_name}_pop(tb, {c});")
        else:
            self.out(f"{c}->q[{c}->w] = {value};")
            self.out(f"{ch.c_name}_push(tb, {c});")


class PformProgram:
    """The C text for processes and the channels between them. ``types`` is
    ``TypeMapper.types`` of ``zuspec-fe-sv``."""

    def __init__(self, types: Mapping[str, ir.DataType]):
        self.types = TypeTable(types)
        #: The C of the objects that the processes call: ``objects.bind``.
        self.objects = Objects(self.types)
        self._channels: Dict[Tuple[str, int], Channel] = {}
        self._processes: Dict[str, str] = {}
        #: The innermost loops that wait, of all processes so far.
        self.loops: List[Loop] = []
        #: For each process its plain inputs: name -> member of its ports struct.
        #: The user sets all of them.
        self.inputs: Dict[str, Dict[str, str]] = {}

    def channel(self, item_type: ir.DataType, capacity: int) -> Channel:
        """The channel type for an ``ItemChannel``'s item type and capacity."""
        ty = self.types.ty(item_type)
        if capacity < 1:
            raise ProcError("a channel that holds no item is not supported")
        key = (ty, capacity)
        if key not in self._channels:
            self._channels[key] = Channel(
                ty, capacity, f"zsp_ch{len(self._channels)}_"
                f"{self.types.store(ty) if ty.struct else f'u{ty.width}'}_x{capacity}")
        return self._channels[key]

    def process(self, name: str, comp: ir.DataTypeComponent,
                channels: Mapping[str, Channel]) -> None:
        """Adds the C function ``name`` for the P-form module ``comp``;
        ``channels`` has the channel at each of its ports."""
        blocks = comp.proc_blocks
        if len(blocks) != 1 or blocks[0].kind is not ir.ProcKind.TASK:
            raise ProcError(f"'{comp.name}' is not a P-form module: it needs one process "
                            "that waits in get and put", getattr(comp, "loc", None))
        if name in self._processes:
            raise ProcError(f"two processes with the name '{name}'")
        ports = ports_of(self.types, comp, channels)
        functions = Functions(self.types, comp.proc_funcs, f"{name}_fn", self.objects.of(comp))
        p = _Process(name, self.types, functions, ports)
        members = inputs_of(self.types, comp)
        p.inputs = inputs_of(self.types, comp, "l->io->")
        try:
            p.list(blocks[0].body, top=True)
        except ProcError as err:
            if err.loc is None:
                err.loc = blocks[0].loc
            raise
        self.loops += p.loops
        self.inputs[name] = {n: c for n, (_, c) in members.items()}
        self._processes[name] = functions.text() + "\n" + _PROCESS.format(
            name=name, body="\n".join(p.lines), runs="".join(f"{x}\n" for x in p.runs),
            ports="\n".join([*(f"    {ch.c_name} *{c_ident(n)};" for n, (_, ch) in ports.items()),
                             *(f"    {self.types.declare(t, c)};" for t, c in members.values())]),
            locals="\n".join(f"    {d}" for d in p.declarations()))

    def text(self) -> str:
        """The whole C file."""
        chans: List[str] = [_CHANNEL.format(name=c.c_name, cap=c.capacity,
                                            item=self.types.store(c.item))
                            for c in self._channels.values()]
        return "\n".join([HEAD, self.objects.text(), PRELUDE, self.types.declarations(), *chans,
                          *self._processes.values()])
