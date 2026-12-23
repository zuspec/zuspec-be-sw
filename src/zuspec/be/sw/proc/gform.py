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

A module must look at ``item`` only when ``has`` is true, load only when there
is ``room`` and pop only when there is an item. Without an item the RTL shows
what its buffer last held, and the C shows something else: the two differ.
``ZSP_GFORM_CHECK(condition, text)`` sees a break of these rules when it runs; it
is empty unless defined before the text, so define it in every comparison.
"""
import dataclasses as dc
from typing import Dict, List, Mapping, Sequence, Set, Tuple

import zuspec.ir.core as ir

from .expr import PRELUDE
from .stmts import Functions, StmtEmitter, port_call, walk
from .types import ProcError, Ty, TypeTable, c_ident

HEAD = """\
#include <stdint.h>
#include <string.h>
#ifndef ZSP_GFORM_CHECK
#define ZSP_GFORM_CHECK(cond, text) ((void)0)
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
static inline const {item} *{name}_item(const {name} *c) {{
    ZSP_GFORM_CHECK({name}_has(c), "item without has");
    return &c->q[c->get & {mask}];
}}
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

    def call_type(self, e):
        pc = port_call(e)
        if pc is None:
            return self.functions.type(e)
        port, method, args = pc
        ch, _ = self._port(port, {"get": ("has", "item"), "put": ("room",)}, method, args, 0)
        return ch.item if method == "item" else Ty(1)

    def call_text(self, e, emitter):
        pc = port_call(e)
        if pc is None:
            return self.functions.call(e, emitter)
        self.call_type(e)
        ch, c = self.ports[pc[0]][1], f"p_{c_ident(pc[0])}"
        text = f"{ch.c_name}_{pc[1]}({c})"
        return f"(*{text})" if pc[1] == "item" else text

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

    def assign(self, to, value):
        super().assign(to, value)
        if self._nonblocking:
            self.written.add(_root(to))

    def action(self, s) -> None:
        if not isinstance(s, ir.StmtIf) or "fw_action" not in s.pragmas or s.orelse:
            raise ProcError("a statement that is not a guarded action", getattr(s, "loc", None))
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


class GformProgram:
    """The C text for clusters of G-form modules. ``types`` is
    ``TypeMapper.types`` of ``zuspec-fe-sv``."""

    def __init__(self, types: Mapping[str, ir.DataType]):
        self.types = TypeTable(types)
        self._channels: Dict[Tuple[Ty, int, int], GChannel] = {}
        self._texts: Dict[str, str] = {}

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

    def _module(self, name: str, comp: ir.DataTypeComponent,
                channels: Mapping[str, GChannel]) -> List[str]:
        """Adds the C of a module; returns its ports in the order of ``step``."""
        blocks = comp.proc_blocks
        if len(blocks) != 1 or blocks[0].kind is not ir.ProcKind.STEP:
            raise ProcError(f"'{comp.name}' is not a G-form module: it needs one always_ff "
                            "with guarded actions", getattr(comp, "loc", None))
        blk, ports = blocks[0], {}
        for ep in comp.api_endpoints:
            way = {"fw_get_if": "get", "fw_put_if": "put"}.get(ep.api)
            if way is None:
                raise ProcError(f"port '{ep.name}' is a {ep.api}", ep.loc)
            ch = channels.get(ep.name)
            if ch is None:
                raise ProcError(f"no channel for port '{ep.name}'", ep.loc)
            if self.types.ty(ep.api_params["T"]) != ch.item:
                raise ProcError(f"port '{ep.name}' and its channel have different items", ep.loc)
            ports[ep.name] = (way, ch)
        functions = Functions(self.types, comp.proc_funcs, f"{name}_fn")
        n = 0
        while n < len(blk.body) and isinstance(blk.body[n], ir.StmtAnnAssign):
            n += 1
        m = _Module(self.types, functions, ports)
        try:
            init = m.registers(blk.body[:n])
            m.block(blk.reset_body or [])
            if m.locals or m.copies:
                raise ProcError("the reset reads what it writes, or has locals")
            reset, m.lines, m.written = m.lines, [], set()
            for s in blk.body[n:]:
                m.action(s)
        except ProcError as err:
            if err.loc is None:
                err.loc = blk.loc
            raise
        store = self.types.store
        self._texts[name] = functions.text() + "\n" + _MODULE.format(
            name=name, init="\n".join(init), reset="\n".join(reset), body="\n".join(m.lines),
            state="\n".join(f"    {store(t)} {c};" for t, c in m.state) or "    uint8_t none;",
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
        at: Dict[str, Dict[str, str]] = {i: {} for i in modules}
        for ch in channels:
            for end in (ch.producer, ch.consumer):
                if end.is_pins:
                    continue
                if end.inst not in at:
                    raise ProcError(f"channel '{ch.name}' is at '{end.inst}', "
                                    "which is not a module of this cluster")
                at[end.inst][end.port] = ch.name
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
                    for bit, e in ((1, ch.consumer), (2, ch.producer)) if not e.is_pins]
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

    def text(self) -> str:
        """The whole C file."""
        return "\n".join([HEAD, PRELUDE, self.types.declarations(),
                          *map(self._channel_text, self._channels.values()),
                          *self._texts.values()])
