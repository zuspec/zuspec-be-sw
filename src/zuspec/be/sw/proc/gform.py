"""G-form modules (guarded actions in one ``always_ff``) as C, clock by clock.

A module becomes a struct with its registers and a ``step`` function, which is
one clock edge: each action whose guard is true is done, and all of them see
the registers and channels as they were before the edge. A *cluster* is a set
of modules with the channels between them and one ``edge`` function.

A module in which no action fired sleeps: its guards read only its registers
and its channels, so nothing changes until ``has`` or ``room`` of a channel
goes up. A channel in which nothing can move is not looked at either.

A channel is an ``rv_if`` with a buffer at each end. An item is loaded, moves
from the put to the get buffer (one handshake at the pins of the RTL), and is
popped; ``put``, ``mv`` and ``get`` count these, and the item stays in place.
At an end that is at the pins, who drives the pins calls ``load`` and ``pop``.

A module loads only when there is ``room`` and pops only when there is an item.
``ZSP_GFORM_CHECK(condition, text)`` sees a break of this when it runs; it is empty
unless defined before the text.

``item`` may be read without ``has``, but nothing may depend on it: the RTL shows
what its buffer last held, and the C something else. The C cannot see such a use;
a comparison finds it if the RTL shows random data there (``RV_IF_POISON``).

``cluster`` gives the same as the RTL in every clock. ``cluster_runs`` gives up the
clock: a module does all the clocks it can at once, while its neighbours stand still.
What each module does is what it does in the RTL when ``has`` and ``room`` come at those
times, so items and order on every channel are those of the RTL *if they do not depend
on time*. A module for which that cannot be shown (``choice.py``: it does something else
while an item is absent, say, or counts clocks) is refused, unless its source has the mark
``(* fw_choice *)``: any of its possible results is right, and this gives one. A clock in which one action is alone goes the short way:
that action's body, again while its guard holds and no other one does. Both are
asked in each round, so nothing is assumed about which actions exclude each other.
"""
import contextlib
import dataclasses as dc
from typing import Dict, List, Mapping, Sequence, Set, Tuple

import zuspec.ir.core as ir

from .choice import depends_on_time
from .expr import PRELUDE
from .pruns import RunLoop, process_run
from .objects import Objects
from .stmts import Functions, StmtEmitter, port_call, ports_of, walk
from .types import ProcError, Ty, TypeTable, c_ident

HEAD = """\
#include <stdint.h>
#include <string.h>
#ifndef ZSP_GFORM_CHECK
#define ZSP_GFORM_CHECK(cond, text) ((void)0)
#endif
#ifndef ZSP_ON_PUSH
#define ZSP_ON_PUSH(channel, item) ((void)0)
#endif
"""

_CHANNEL = """\
/* put buffer {P}, get buffer {G} (0: that end is at the pins) */
typedef struct {{
    {item} q[{size}];
    uint32_t put, mv, get;      /* items loaded, moved to the get buffer, popped */
    uint8_t load, pop;          /* done in this clock, counted at its end */
    uint8_t busy;               /* something changes at the next edge */
}} {name};
static inline int {name}_room(const {name} *c) {{ return {room}; }}
static inline int {name}_has(const {name} *c) {{ return {has}; }}
static inline const {item} *{name}_item(const {name} *c) {{ return &c->q[c->get & {mask}]; }}
static inline void {name}_load({name} *c, {item} v) {{
    ZSP_GFORM_CHECK({name}_room(c), "load without room");
    c->q[c->put & {mask}] = v; c->load = 1; c->busy = 1;
}}
static inline void {name}_pop({name} *c) {{
    ZSP_GFORM_CHECK({name}_has(c), "pop without an item");
    c->pop = 1; c->busy = 1;
}}
/* the end of a clock; 1: there is an item now, 2: there is room now */
static inline unsigned {name}_commit({name} *c) {{
    int has = {name}_has(c), room = {name}_room(c);
    uint32_t move = {move};
    c->put += c->load; c->mv += move; c->get += c->pop;
    c->load = c->pop = 0;
    c->busy = {busy};
    return (unsigned)(!has && {name}_has(c)) | (unsigned)(!room && {name}_room(c)) << 1;
}}
"""

_MODULE = """\
typedef struct {{
{state}
}} {name}_t;
static inline void {name}_init({name}_t *s) {{
    memset(s, 0, sizeof(*s));
{init}
}}
/* a clock edge with reset */
static inline void {name}_reset({name}_t *s) {{
    (void)s;
{reset}
}}
/* a clock edge; returns whether an action fired */
static inline int {name}_step({params}) {{
    int fired = 0;
    (void)s;
{locals}
{body}
    return fired;
}}
"""


_RUN_CHANNEL = """\
/* {cap} item(s), of one producer and one consumer */
typedef struct {{
    {item} q[{size}];
    uint32_t put, get;          /* items put in and taken out */
    uint8_t news;               /* 1: items for the consumer, 2: places for the producer */
}} {name};
static inline uint32_t {name}_items(const {name} *c) {{ return c->put - c->get; }}
static inline uint32_t {name}_places(const {name} *c) {{ return {cap}u - (c->put - c->get); }}
/* the k-th item, and the k-th free place */
static inline const {item} *{name}_item(const {name} *c, uint32_t k) {{ return &c->q[(c->get + k) & {mask}]; }}
static inline {item} *{name}_place({name} *c, uint32_t k) {{ return &c->q[(c->put + k) & {mask}]; }}
/* k places are filled, k items are no longer needed */
static inline void {name}_pushed({name} *c, uint32_t k) {{ c->put += k; if (k) c->news |= 1; }}
static inline void {name}_popped({name} *c, uint32_t k) {{ c->get += k; if (k) c->news |= 2; }}
"""

# RUN_CLOCKS: a module that never waits must not keep the others from running.
_RUN_MODULE = """\
typedef struct {{
{state}
}} {name}_t;
static inline void {name}_init({name}_t *s) {{
    memset(s, 0, sizeof(*s));
{init}
{reset}
}}
/* as many clocks as an action fires in; returns whether there may be more */
static int {name}_run({params}) {{
{enter}
    uint32_t left = {clocks}u;
    int fired;
{ports}
    (void)s;
    do {{
{alone}
        fired = 0;
{locals}
{body}
{count}
    }} while (fired && left && --left);
{leave}
{commit}
    return fired;
}}
"""
RUN_CLOCKS = 65536


@dc.dataclass(frozen=True)
class RunChannel:
    """The C type of a channel between modules that run many clocks at once."""
    item: Ty
    capacity: int
    c_name: str


@dc.dataclass(frozen=True)
class GChannel:
    """The C type of a channel: its item, its two buffers, its name."""
    item: Ty
    put_buf: int
    get_buf: int
    c_name: str


def _root(e):
    while not isinstance(e, ir.ExprRefLocal):
        e = getattr(e, "value", None)
        if e is None:
            return None
    return e.name


class _Module(StmtEmitter):
    """The actions of one module. A register is written in place; a read that
    may come after a write in the same edge takes the copy ``o_<name>``."""

    def __init__(self, types: TypeTable, functions: Functions,
                 ports: Mapping[str, Tuple[str, GChannel]]):
        super().__init__(types, functions, "s->")
        self.ports = ports          # port: ("get" or "put", its channel)
        self.regs: Dict[str, Tuple[Ty, str]] = {}
        self.written: Set[str] = set()      # registers written before this place
        self.copies: Dict[str, str] = {}    # register: its copy
        self._target = False                # inside the target of an assignment
        self._nonblocking = False
        self._in_action = False

    def registers(self, decls) -> List[str]:
        """Declares them; returns the C of their first values."""
        for s in decls:
            self.list([s], top=True)
        self.regs = {n: v for n, v in self._names[0].items()}
        self.state, self.locals = self.locals, []
        init, self.lines = self.lines, []
        self.prefix = "v_"
        return init

    # ---- the scope

    def lookup(self, name):
        found = super().lookup(name)
        reg = self.regs.get(name)
        if reg is None or found is not reg:         # not a register, or hidden by a local
            return found
        if not self._target and name in self.written:
            if reg[0].count:
                raise ProcError(f"array '{name}' is read after an action that writes it: put the "
                                "action that reads it first (in one clock both see the old value)")
            c = self.copies.setdefault(name, "o_" + reg[1][len("s->"):])
            return reg[0], c
        return found

    def _is_reg(self, name) -> bool:
        return name in self.regs and StmtEmitter.lookup(self, name) is self.regs[name]

    def _port(self, port, methods, method, args, n):
        if port not in self.ports:
            raise ProcError(f"'{port}' is not a port of this module")
        way, ch = self.ports[port]
        if method not in methods[way] or len(args) != n:
            raise ProcError(f"'{port}.{method}' with {len(args)} argument(s) is not a channel "
                            f"call for this port: it has {', '.join(methods[way])}")
        return ch, f"p_{c_ident(port)}"

    def channel_type(self, port, method, args):
        ch, _ = self._port(port, {"get": ("has", "item"), "put": ("room",)}, method, args, 0)
        return ch.item if method == "item" else Ty(1)

    def channel_text(self, port, method, args):
        self.channel_type(port, method, args)
        text = f"{self.ports[port][1].c_name}_{method}(p_{c_ident(port)})"
        return f"(*{text})" if method == "item" else text

    # ---- statements

    def stmt(self, s):
        if isinstance(s, ir.StmtAssign):
            if len(s.targets) != 1:
                raise ProcError("an assignment to more than one target")
            self._nonblocking = bool(s.pragmas.get("nonblocking"))
            try:
                self.assign(s.targets[0], s.value)
            finally:
                self._nonblocking = False
        elif isinstance(s, ir.StmtIf):
            before = set(self.written)
            self.out(f"if ({self.em.true(s.test)}) {{")
            self._nest(s.body)
            if s.orelse:
                after, self.written = self.written, before
                self.out("} else {")
                self._nest(s.orelse)
                self.written |= after
            self.out("}")
        else:
            if isinstance(s, (ir.StmtWhile, ir.StmtFor)):
                # A read comes after the writes of the pass before.
                self.written |= {_root(t) for x in walk(s) if isinstance(x, ir.StmtAssign)
                                 for t in x.targets if self._is_reg(_root(t))}
            super().stmt(s)

    def channel_call(self, port, method, args):
        if not self._in_action:
            raise ProcError(f"'{port}.{method}' outside an action")
        load = method == "load"
        ch, c = self._port(port, {"get": ("pop",), "put": ("load",)}, method, args, int(load))
        value = f", {self.em.assign(args[0], ch.item)}" if load else ""
        self.out(f"{ch.c_name}_{method}({c}{value});")

    def _path(self, e):
        name = _root(e)
        if name is not None and self._is_reg(name) != self._nonblocking:
            raise ProcError(f"'{name}' is a register of the module: write it with '<='"
                            if not self._nonblocking else
                            f"'{name}' is a local of the action: write it with '='", e.loc)
        before, self._target = self._target, True
        try:
            return super()._path(e)
        finally:
            self._target = before

    def index(self, e, count):
        # Read, not written: a register in it has its value from before the edge.
        before, self._target = self._target, False
        try:
            return super().index(e, count)
        finally:
            self._target = before

    def assign(self, to, value):
        super().assign(to, value)
        if self._nonblocking:
            self.written.add(_root(to))

    def action(self, s) -> None:
        if not isinstance(s, ir.StmtIf) or "fw_action" not in s.pragmas or s.orelse:
            raise ProcError("a statement that is not a guarded action", getattr(s, "loc", None))
        if self.functions.calls_object(s.test):
            # It would be called more or less often than in the RTL, and a
            # module at rest would not see its result change.
            raise ProcError("a call of an object in the guard of an action", s.test.loc or s.loc)
        self._in_action = True
        self.out(f"/* {c_ident(str(s.pragmas['fw_action']))} */")
        self.list([s])
        self._in_action = False
        assert self.lines[-1].strip() == "}"
        self.lines.insert(-1, "        fired = 1;")

    def copy_lines(self) -> List[str]:
        """The copies, before anything is written."""
        return [f"    const {self.types.store(self.regs[n][0])} {c} = {self.regs[n][1]};"
                for n, c in self.copies.items()]


def _ring(c) -> int:
    """Places in the ring: a power of two, as the counters wrap at 2**32."""
    size = 1
    while size < c.capacity:
        size *= 2
    return size


class _RunModule(_Module):
    """The same, for many clocks in one call: port ``p`` has ``n_p`` items or
    places, ``k_p`` of them are used, and ``d_p`` says that this clock uses one.
    Registers are worked on in a copy, ``s``; an array stays in place, at ``sp``."""

    def arrays_in_place(self) -> None:
        for n, (ty, c) in self.regs.items():
            if ty.count:
                self.regs[n] = self._names[0][n] = (ty, "sp->" + c[len("s->"):])

    def enter_leave(self, name) -> Tuple[List[str], List[str]]:
        """Takes the copy, and writes it back."""
        if not any(ty.count for ty, _ in self.state):
            return [f"{name}_t s0 = *sp, *const s = &s0;"], ["*sp = s0;"]
        one = [c for ty, c in self.state if not ty.count]
        return ([f"{name}_t s0, *const s = &s0;   /* without its arrays: they stay at sp */",
                 *(f"s0.{c} = sp->{c};" for c in one)], [f"sp->{c} = s0.{c};" for c in one])

    def channel_text(self, port, method, args):
        self.channel_type(port, method, args)
        p = c_ident(port)
        return f"q_{p}[(i_{p} + k_{p}) & m_{p}]" if method == "item" else f"(k_{p} < n_{p})"

    def channel_call(self, port, method, args):
        if not self._in_action:
            raise ProcError(f"'{port}.{method}' outside an action")
        load = method == "load"
        ch, _ = self._port(port, {"get": ("pop",), "put": ("load",)}, method, args, int(load))
        p = c_ident(port)
        self.out(f"ZSP_GFORM_CHECK(k_{p} < n_{p}, "
                 f"\"{'load without room' if load else 'pop without an item'}\");")
        if load:
            self.out(f"q_{p}[(i_{p} + k_{p}) & m_{p}] = {self.em.assign(args[0], ch.item)};")
        self.out(f"d_{p} = 1;")

    def alone(self, s) -> None:
        """The body of an action, without its guard."""
        self._in_action = True
        self._nest(s.body)
        self._in_action = False

    def flags(self, ports) -> List[str]:
        return [f"    int d_{c_ident(p)} = 0;" for p in ports]

    def count(self, ports) -> List[str]:
        """The end of a clock."""
        lines = []
        for p in ports:
            c = c_ident(p)
            hook = f"ZSP_ON_PUSH(c_{c}, &q_{c}[(i_{c} + k_{c}) & m_{c}]); " if self.ports[p][0] == "put" else ""
            lines.append(f"    if (d_{c}) {{ {hook}k_{c}++; }}")
        return lines


@contextlib.contextmanager
def _located(blk):
    """An error without a place gets that of the block."""
    try:
        yield
    except ProcError as err:
        if err.loc is None:
            err.loc = blk.loc
        raise


def _calls(node, objects) -> List[str]:
    """The ports that are loaded or popped below ``node``, each once."""
    calls = (port_call(x) for x in walk(node) if isinstance(x, ir.ExprCall))
    return list(dict.fromkeys(c[0] for c in calls if c and c[0] not in objects and c[1] in ("load", "pop")))


def _is_process(comp: ir.DataTypeComponent) -> bool:
    """Whether a module has the P-form."""
    return any(b.kind is ir.ProcKind.TASK for b in comp.proc_blocks)


class GformProgram:
    """The C text for clusters of G-form modules. ``types`` is
    ``TypeMapper.types`` of ``zuspec-fe-sv``."""

    def __init__(self, types: Mapping[str, ir.DataType]):
        self.types = TypeTable(types)
        #: The C of the objects that the modules call: ``objects.bind``.
        self.objects = Objects(self.types)
        self._channels: Dict[Tuple[Ty, int, int], GChannel] = {}
        self._run_channels: Dict[Tuple[Ty, int], RunChannel] = {}
        self._texts: Dict[str, str] = {}
        #: The innermost loops that wait, of all P-form modules in ``cluster_runs``.
        self.loops: List[RunLoop] = []
        #: For each cluster of ``cluster_runs`` the plain inputs of its modules:
        #: ``<instance>.<input>`` -> member of ``<cluster>_t``. The user sets all of them.
        self.inputs: Dict[str, Dict[str, str]] = {}
        self._inputs: Dict[str, Dict[str, str]] = {}    # for each module, in its struct

    def channel(self, ch: ir.ItemChannel) -> GChannel:
        """The C type of a channel."""
        P, G, loc = ch.put_buf, ch.get_buf, getattr(ch, "loc", None)
        if ch.slots:
            raise ProcError(f"channel '{ch.name}': a slot between the buffers is not supported "
                            "in a cluster", loc)
        if ch.producer.is_pins and ch.consumer.is_pins:
            raise ProcError(f"channel '{ch.name}' has pins at both ends", loc)
        for end, n, what in ((ch.producer, P, "put"), (ch.consumer, G, "get")):
            if end.is_pins != (n == 0):
                raise ProcError(f"channel '{ch.name}': a {what} buffer of {n} item(s) "
                                f"at {'the pins' if end.is_pins else 'a module'}", loc)
        ty = self.types.ty(ch.item_type)
        key = (ty, P, G)
        if key not in self._channels:
            item = self.types.store(ty) if ty.struct else f"u{ty.width}"
            self._channels[key] = GChannel(
                ty, P, G, f"zsp_gch{len(self._channels)}_{item}_x{P}_{G}")
        return self._channels[key]

    def _channel_text(self, c: GChannel) -> str:
        P, G = c.put_buf, c.get_buf
        size = 1
        while size < P + G:
            size *= 2               # the counters wrap at 2**32
        ready = "c->put != c->mv && c->mv - c->get < %du" % G
        return _CHANNEL.format(
            name=c.c_name, item=self.types.store(c.item), P=P, G=G, size=size,
            mask=f"{size - 1}u",
            room=f"c->put - c->mv < {P}u" if P else f"c->mv - c->get < {G}u",
            has="c->mv != c->get" if G else "c->put != c->mv",
            move="c->load" if not P else "c->pop" if not G else ready,
            busy=ready if P and G else "0")

    def _read(self, name: str, comp: ir.DataTypeComponent, channels: Mapping):
        """The block of a module, its ports, how many registers it declares, and its functions."""
        blocks = comp.proc_blocks
        if len(blocks) != 1 or blocks[0].kind is not ir.ProcKind.STEP:
            raise ProcError(f"'{comp.name}' is not a G-form module: it needs one always_ff "
                            "with guarded actions", getattr(comp, "loc", None))
        if comp.fields:
            raise ProcError(f"'{comp.fields[0].name}' of '{comp.name}': a plain port at a G-form "
                            "module is not supported", comp.fields[0].loc)
        blk, ports = blocks[0], ports_of(self.types, comp, channels)
        functions = Functions(self.types, comp.proc_funcs, f"{name}_fn", self.objects.of(comp))
        n = 0
        while n < len(blk.body) and isinstance(blk.body[n], ir.StmtAnnAssign):
            n += 1
        return blk, ports, n, functions

    @staticmethod
    def _first(m: _Module, blk, n: int) -> Tuple[List[str], List[str]]:
        """Declares the registers; the C of their first values and of the reset."""
        init = m.registers(blk.body[:n])
        m.block(blk.reset_body or [])
        if m.locals or m.copies:
            raise ProcError("the reset reads what it writes, or has locals")
        reset, m.lines, m.written = m.lines, [], set()
        return init, reset

    def _module(self, name: str, comp: ir.DataTypeComponent,
                channels: Mapping[str, GChannel]) -> List[str]:
        """Adds the C of a module; returns its ports in the order of ``step``."""
        blk, ports, n, functions = self._read(name, comp, channels)
        m = _Module(self.types, functions, ports)
        with _located(blk):
            init, reset = self._first(m, blk, n)
            for s in blk.body[n:]:
                m.action(s)
        store = self.types.store
        self._texts[name] = functions.text() + "\n" + _MODULE.format(
            name=name, init="\n".join(init), reset="\n".join(reset), body="\n".join(m.lines),
            state="\n".join(f"    {self.types.declare(t, c)};" for t, c in m.state) or "    uint8_t none;",
            params=", ".join([f"{name}_t *s", *(f"{ch.c_name} *p_{c_ident(p)}"
                                                for p, (_, ch) in ports.items())]),
            locals="\n".join([*m.copy_lines(), *(f"    {d}" for d in m.declarations(" = {0}"))]))
        return list(ports)

    def cluster(self, name: str, modules: Mapping[str, ir.DataTypeComponent],
                channels: Sequence[ir.ItemChannel]) -> None:
        """Adds ``<name>_t`` with ``<name>_init``, ``_reset`` and ``_edge`` for
        the modules by instance name and the channels between them. Its
        channels are the members ``c_<channel>``, its modules ``m_<instance>``."""
        if name in self._texts:
            raise ProcError(f"two clusters with the name '{name}'")
        ctype = {ch.name: self.channel(ch) for ch in channels}
        at = self._ends(modules, channels)
        fields, init, reset, step, commit = [], [], [], [], []
        for i, comp in modules.items():
            c, f = c_ident(i), f"{name}_{c_ident(i)}"
            ports = self._module(f, comp, {p: ctype[n] for p, n in at[i].items()})
            args = "".join(f", &t->c_{c_ident(at[i][p])}" for p in ports)
            fields += [f"    {f}_t m_{c};", f"    uint8_t awake_{c};"]
            init.append(f"    {f}_init(&t->m_{c}); t->awake_{c} = 1;")
            reset.append(f"    {f}_reset(&t->m_{c}); t->awake_{c} = 1;")
            step.append(f"    if (t->awake_{c}) t->awake_{c} = (uint8_t){f}_step(&t->m_{c}{args});")
        for ch in channels:
            c, ty = f"t->c_{c_ident(ch.name)}", ctype[ch.name].c_name
            fields.append(f"    {ty} c_{c_ident(ch.name)};")
            reset.append(f"    {c}.put = {c}.mv = {c}.get; {c}.load = {c}.pop = {c}.busy = 0;")
            wake = [f" if (r & {bit}) t->awake_{c_ident(e.inst)} = 1;"
                    for bit, e in ((1, ch.consumer), (2, ch.producer))
                    if not e.is_pins and not e.idle]
            commit.append(f"    if ({c}.busy) {{ r = {ty}_commit(&{c});{''.join(wake)} }}")
        left = [f"t->awake_{c_ident(i)}" for i in modules] + \
               [f"t->c_{c_ident(ch.name)}.busy" for ch in channels]
        nl = "\n"
        self._texts[name] = (
            f"typedef struct {{\n{nl.join(fields)}\n}} {name}_t;\n"
            f"static inline void {name}_init({name}_t *t) {{\n    memset(t, 0, sizeof(*t));\n"
            f"{nl.join(init)}\n}}\n"
            f"/* a clock edge with reset */\n"
            f"static inline void {name}_reset({name}_t *t) {{\n{nl.join(reset)}\n}}\n"
            f"/* A clock edge. Returns 0 if the next one changes nothing, unless a channel\n"
            f"   at the pins is loaded or popped before it. */\n"
            f"static inline int {name}_edge({name}_t *t) {{\n    unsigned r = 0;\n"
            f"{nl.join(step)}\n{nl.join(commit)}\n    (void)r;\n"
            f"    return {' | '.join(left) or '0'};\n}}\n")

    @staticmethod
    def _ends(modules, channels) -> Dict[str, Dict[str, str]]:
        """For each module: its ports, and the channel at each."""
        for what, names in (("modules", modules), ("channels", [ch.name for ch in channels])):
            seen: Dict[str, str] = {}
            for n in names:
                if seen.setdefault(c_ident(n), n) != n:
                    raise ProcError(f"the {what} '{seen[c_ident(n)]}' and '{n}' have the same "
                                    f"name in C, {c_ident(n)}")
        at: Dict[str, Dict[str, str]] = {i: {} for i in modules}
        for ch in channels:
            for end in (ch.producer, ch.consumer):
                if end.is_pins or end.idle:
                    continue
                if end.inst not in at:
                    raise ProcError(f"channel '{ch.name}' is at '{end.inst}', "
                                    "which is not a module of this cluster")
                at[end.inst][end.port] = ch.name
        return at

    # ---- many clocks at once

    def run_channel(self, item_type: ir.DataType, capacity: int) -> RunChannel:
        """The C type of a channel in ``cluster_runs``."""
        ty = self.types.ty(item_type)
        if capacity < 1:
            raise ProcError(f"a channel for {capacity} items")
        key = (ty, capacity)
        if key not in self._run_channels:
            item = self.types.store(ty) if ty.struct else f"u{ty.width}"
            self._run_channels[key] = RunChannel(
                ty, capacity, f"zsp_rch{len(self._run_channels)}_{item}_x{capacity}")
        return self._run_channels[key]

    def _run_channel_text(self, c: RunChannel) -> str:
        size = _ring(c)
        return _RUN_CHANNEL.format(name=c.c_name, item=self.types.store(c.item), cap=c.capacity,
                                   size=size, mask=f"{size - 1}u")

    def _run_module(self, name: str, comp: ir.DataTypeComponent,
                    channels: Mapping[str, RunChannel]) -> List[str]:
        """Adds the C of a module that runs; returns its ports in the order of ``run``."""
        if _is_process(comp):
            ports, self._texts[name], loops, self._inputs[name] = process_run(
                name, comp, self.types, channels, _ring, self.objects)
            self.loops += loops
            return ports
        blk, ports, n, functions = self._read(name, comp, channels)
        actions, alone = blk.body[n:], []

        def emitter():
            m = _RunModule(self.types, functions, ports)
            first = self._first(m, blk, n)
            m.arrays_in_place()
            return m, first
        with _located(blk):
            m, (init, reset) = emitter()
            for s in actions:
                m.action(s)             # refuses what is not a guarded action
            if not blk.pragmas.get("fw_choice"):
                why = depends_on_time(actions, blk.reset_body or [], set(m.regs), {
                    r for r, (ty, _) in m.regs.items() if ty.width == 1 and not ty.count and not ty.struct})
                if why:
                    raise ProcError(f"the result of '{comp.name}' may depend on when items arrive, and C in runs "
                                    f"does not keep that: {why[0]}. If each such result is right, say so: "
                                    f"(* fw_choice *) before 'module'", why[1])
            for s in actions:
                uses = _calls(s, functions.objects)
                if not uses:
                    continue            # nothing to repeat: its state changes, no item moves
                x, _ = emitter()
                test = [f"({x.em.true(s.test)})"] + \
                       [f"!({x.em.true(o.test)})" for o in actions if o is not s]
                x.alone(s)
                alone += [f"/* {c_ident(str(s.pragmas['fw_action']))} alone */",
                          f"while (left && {' && '.join(test)}) {{",
                          *x.flags(uses), *x.copy_lines(),
                          *(f"    {d}" for d in x.declarations(" = {0}")),
                          *x.lines, *x.count(uses), "    left--;", "}"]
        store, at, commit = self.types.store, [], []
        for p, (way, ch) in ports.items():
            c, get = c_ident(p), way == "get"
            at += [f"{store(ch.item)} *restrict const q_{c} = c_{c}->q;",
                   f"const uint32_t i_{c} = c_{c}->{way}, m_{c} = {_ring(ch) - 1}u, "
                   f"n_{c} = {ch.c_name}_{'items' if get else 'places'}(c_{c});",
                   f"uint32_t k_{c} = 0;"]
            commit.append(f"{ch.c_name}_{'popped' if get else 'pushed'}(c_{c}, k_{c});")
        pad = lambda lines, k: "\n".join(" " * k + x for x in lines)
        enter, leave = m.enter_leave(name)
        self._texts[name] = functions.text() + "\n" + _RUN_MODULE.format(
            name=name, clocks=RUN_CLOCKS, init="\n".join(init), reset="\n".join(reset),
            state="\n".join(f"    {self.types.declare(t, c)};" for t, c in m.state) or "    uint8_t none;",
            params=", ".join([f"{name}_t *sp", *(f"{ch.c_name} *c_{c_ident(p)}"
                                                 for p, (_, ch) in ports.items())]),
            enter=pad(enter, 4), leave=pad(leave, 4),
            ports=pad(at, 4), alone=pad(alone, 8), commit=pad(commit, 4),
            locals=pad([*m.flags(ports), *m.copy_lines(),
                        *(f"    {d}" for d in m.declarations(" = {0}"))], 4),
            body=pad(m.lines, 4), count=pad(m.count(ports), 4))
        return list(ports)

    def cluster_runs(self, name: str, modules: Mapping[str, ir.DataTypeComponent],
                     channels: Sequence[ir.ItemChannel], room: Mapping[str, int] = {}) -> None:
        """Adds ``<name>_t`` with ``<name>_init`` (state after the reset) and
        ``<name>_run`` for the modules and channels, named as in ``cluster``.
        ``room``: the size of a channel, if not the RTL's; a long run needs much.
        A module may also have the P-form (:mod:`.pruns`). ``inputs[name]`` then
        says which plain inputs the user sets after ``<name>_init``."""
        if name in self._texts:
            raise ProcError(f"two clusters with the name '{name}'")
        for n in set(room) - {ch.name for ch in channels}:
            raise ProcError(f"room for '{n}', which is not a channel")
        ctype = {ch.name: self.run_channel(ch.item_type, room.get(ch.name, ch.capacity))
                 for ch in channels}
        fields, init, step, left = [], [], [], []
        inputs = self.inputs[name] = {}
        for i, ends in self._ends(modules, channels).items():
            c, f = c_ident(i), f"{name}_{c_ident(i)}"
            if len(set(ends.values())) < len(ends) and _is_process(modules[i]):
                # it could go on for ever in one call
                raise ProcError(f"'{modules[i].name}' has both ends of a channel, which is not "
                                "supported for a P-form module", getattr(modules[i], "loc", None))
            ports = self._run_module(f, modules[i], {p: ctype[n] for p, n in ends.items()})
            inputs.update({f"{i}.{n}": f"m_{c}.{m}" for n, m in self._inputs.get(f, {}).items()})
            args = "".join(f", &t->c_{c_ident(ends[p])}" for p in ports)
            fields += [f"    {f}_t m_{c};", f"    uint8_t awake_{c};"]
            init.append(f"    {f}_init(&t->m_{c}); t->awake_{c} = 1;")
            news = [(f"t->c_{c_ident(ch.name)}.news", bit) for ch in channels
                    for bit, e in ((1, ch.consumer), (2, ch.producer))
                    if not e.is_pins and e.inst == i]
            step += [f"    if (t->awake_{c}{''.join(f' || ({x} & {b})' for x, b in news)}) {{",
                     *(f"        {x} &= {3 - b};" for x, b in news),
                     f"        t->awake_{c} = (uint8_t){f}_run(&t->m_{c}{args});", "    }"]
            left += [f"t->awake_{c}", *(f"({x} & {b})" for x, b in news)]
        fields += [f"    {ctype[ch.name].c_name} c_{c_ident(ch.name)};" for ch in channels]
        nl = "\n"
        self._texts[name] = (
            f"typedef struct {{\n{nl.join(fields)}\n}} {name}_t;\n"
            f"static inline void {name}_init({name}_t *t) {{\n    memset(t, 0, sizeof(*t));\n"
            f"{nl.join(init)}\n}}\n"
            f"/* Each module that has something to do runs once. Returns 0 if another call\n"
            f"   changes nothing, unless items or places come at the pins before it. */\n"
            f"static inline int {name}_run({name}_t *t) {{\n{nl.join(step)}\n"
            f"    return {' | '.join(left) or '0'};\n}}\n")

    def text(self) -> str:
        """The whole C file."""
        return "\n".join([HEAD, self.objects.text(), PRELUDE, self.types.declarations(),
                          *map(self._channel_text, self._channels.values()),
                          *map(self._run_channel_text, self._run_channels.values()),
                          *self._texts.values()])
