"""P-form processes as C coroutines on ``zuspec-rt-core``.

A process waits only in ``x.get(v)`` and ``x.put(e)``. It becomes one C
function that is a ``switch`` over the place it goes on from, with a ``case``
label at each wait. C allows such a label inside a loop or an ``if``, so the
control flow is that of the source. All locals live in the frame.

A channel is a ring that holds as many items as the buffers of the ``rv_if``
do. Order and contents are those of the RTL; time is not modelled. A macro
``ZSP_ON_PUSH(channel, item)``, two pointers, defined before the text sees
every item that enters a channel.
"""
import dataclasses as dc
from typing import Dict, List, Mapping, Tuple

import zuspec.ir.core as ir

from .expr import PRELUDE
from .stmts import Functions, StmtEmitter
from .types import ProcError, Ty, TypeTable, c_ident

HEAD = """\
#include <stdarg.h>
#include <string.h>
#include "zsp_timebase.h"
"""

_CHANNEL = """\
/* {cap} item(s), of one producer and one consumer */
typedef struct {{
    {item} q[{cap}];
    uint32_t r, w, n;           /* read and write place, number of items */
    zsp_thread_t *getter, *putter;  /* the thread that waits on each side */
}} {name};
/* the item at q[w] is there now */
static inline void {name}_push(zsp_timebase_t *tb, {name} *c) {{
    zsp_thread_t *t = c->getter;
#ifdef ZSP_ON_PUSH
    ZSP_ON_PUSH(c, &c->q[c->w]);
#endif
    c->w = c->w + 1 == {cap} ? 0 : c->w + 1;
    c->n++;
    if (t) {{ c->getter = 0; zsp_timebase_schedule(tb, t); }}
}}
/* the item at q[r] is no longer needed */
static inline void {name}_pop(zsp_timebase_t *tb, {name} *c) {{
    zsp_thread_t *t = c->putter;
    c->r = c->r + 1 == {cap} ? 0 : c->r + 1;
    c->n--;
    if (t) {{ c->putter = 0; zsp_timebase_schedule(tb, t); }}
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
/* argument at creation: const {name}_ports_t * */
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


@dc.dataclass(frozen=True)
class Channel:
    """The C type of a channel: its item, how many it holds, its name."""
    item: Ty
    capacity: int
    c_name: str


class _Process(StmtEmitter):
    def __init__(self, types: TypeTable, functions: Functions, ports: Mapping[str, Tuple[str, Channel]]):
        super().__init__(types, functions, "l->")
        self.ports = ports          # port: ("get" or "put", its channel)
        self.places = 1
        self._item = None

    def lookup(self, name):
        # "<item>": the item a get takes, as the value of an assignment
        return self._item if name == "<item>" else super().lookup(name)

    def channel_call(self, port, method, args):
        if port not in self.ports:
            raise ProcError(f"'{port}' is not a port of this process")
        allowed, ch = self.ports[port]
        if method != allowed or len(args) != 1:
            raise ProcError(f"'{port}.{method}' with {len(args)} argument(s): this port has "
                            f"only {allowed}(item)")
        c = f"l->io->{c_ident(port)}"
        get = method == "get"
        # What a put sends depends on locals only, and they do not change in
        # the wait: it is computed after it, straight into the channel.
        if get:
            self._item = (ch.item, f"{c}->q[{c}->r]")
        else:
            value = self.em.assign(args[0], ch.item)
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
        self._channels: Dict[Tuple[str, int], Channel] = {}
        self._processes: Dict[str, str] = {}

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
        ports = {}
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
        p = _Process(self.types, functions, ports)
        try:
            p.list(blocks[0].body, top=True)
        except ProcError as err:
            if err.loc is None:
                err.loc = blocks[0].loc
            raise
        self._processes[name] = functions.text() + "\n" + _PROCESS.format(
            name=name, body="\n".join(p.lines),
            ports="\n".join(f"    {ch.c_name} *{c_ident(n)};" for n, (_, ch) in ports.items()),
            locals="\n".join(f"    {d}" for d in p.declarations()))

    def text(self) -> str:
        """The whole C file."""
        chans: List[str] = [_CHANNEL.format(name=c.c_name, cap=c.capacity,
                                            item=self.types.store(c.item))
                            for c in self._channels.values()]
        return "\n".join([HEAD, PRELUDE, self.types.declarations(), *chans,
                          *self._processes.values()])
