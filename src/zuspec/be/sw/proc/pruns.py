"""P-form modules in ``cluster_runs`` of :mod:`.gform`, beside G-form ones.

The process is that of :mod:`.pform`, a ``switch`` over the place it goes on
from, but it is no thread: it is one more function that the cluster calls when
items or places have come at one of its channels. Where it has to wait, it
keeps the place in ``at`` and returns 0. The next call tests again, so a call
for nothing does no harm, and no channel needs to know who waits for it.
A process that waits in a task of an object (:mod:`.objects`) returns 1: the
cluster calls it again each time, and says that it is not at rest.

Such a module needs no ``(* fw_choice *)``: it sees its channels only through
``get`` and ``put``, so its result cannot depend on when items arrive. What an
object gives can depend on it; its C has to care for that.
"""
from typing import Callable, Dict, List, Mapping, Tuple

import zuspec.ir.core as ir

from .pform import Loop as RunLoop
from .pform import _channel, _Process, _Run
from .objects import Objects
from .stmts import Functions, inputs_of, ports_of
from .types import ProcError, TypeTable, c_ident

_MODULE = """\
typedef struct {{
    uint32_t at;                /* where the process goes on, 0: it starts */
{inputs}{locals}
}} {name}_t;
static inline void {name}_init({name}_t *l) {{ memset(l, 0, sizeof(*l)); }}
{runs}/* goes on until it has to wait. Returns 0 if it can do no more then, 1 if it
   waits in a task of an object: call it again */
static int {name}_run({params}) {{
    switch (l->at) {{
    case 0:;
{body}
    l->at = UINT32_MAX;         /* the process has ended */
    }}
    return 0;
}}
"""


def _params(frame: str, ports: Mapping[str, tuple], names) -> str:
    return ", ".join([f"{frame} *l", *(f"{ports[p][1].c_name} *c_{c_ident(p)}" for p in names)])


class _ClusterRun(_Run):
    """The loop without waits, on rings whose counters run on."""

    def __init__(self, process):
        super().__init__(process)
        self.ring = process.ring

    def place(self, p):
        return f"q_{p}[(i_{p} + k_{p}) & m_{p}]"

    def params(self, frame, ports):
        return _params(frame, self.ports, ports)

    def open(self, p, get, ch):
        return [f"{self.types.store(ch.item)} *restrict const q_{p} = c_{p}->q;",
                f"const uint32_t i_{p} = c_{p}->{'get' if get else 'put'}, m_{p} = {self.ring(ch) - 1}u;"]

    def close(self, p, get, ch):
        return f"{ch.c_name}_{'popped' if get else 'pushed'}(c_{p}, k_{p});"


class _ClusterProcess(_Process):
    RUN = _ClusterRun
    FRAME = "_t"

    def __init__(self, name, types, functions, ports, ring):
        super().__init__(name, types, functions, ports)
        self.ring = ring            # places in the ring of a channel
        self._c_names.add("at")     # the struct has it already

    def run_call(self, name, ports):
        return f"{name}({', '.join(['l', *(f'c_{c_ident(p)}' for p in ports)])})"

    def wait_until(self, test, what):
        self.out(f"l->at = {self.places}; /* {what} */ /* fall through */")
        self.out(f"case {self.places}:")
        self.out(f"if (!{test}) return 1;")
        self.places += 1

    def channel_call(self, port, method, args):
        ch = _channel(self.ports, port, method, args)
        c, get = f"c_{c_ident(port)}", method == "get"
        if not get:
            value = self.to_put(args[0], ch.item)
        self.out(f"l->at = {self.places}; /* {port}.{method} */ /* fall through */")
        self.out(f"case {self.places}:")
        self.out(f"if (!{ch.c_name}_{'items' if get else 'places'}({c})) return 0;")
        self.places += 1
        if get:
            self._item = (ch.item, f"(*{ch.c_name}_item({c}, 0))")
            self.assign(args[0], ir.ExprRefLocal(name="<item>"))
            self.out(f"{ch.c_name}_popped({c}, 1);")
        else:
            self.out(f"*{ch.c_name}_place({c}, 0) = {value};")
            self.out(f"ZSP_ON_PUSH({c}, {ch.c_name}_place({c}, 0));")
            self.out(f"{ch.c_name}_pushed({c}, 1);")


def process_run(name: str, comp: ir.DataTypeComponent, types: TypeTable, channels: Mapping[str, tuple],
                ring: Callable, objects: Objects) -> Tuple[List[str], str, List[RunLoop], Dict[str, str]]:
    """(the ports in the order of ``<name>_run``, the C, its loops, its plain
    inputs: name -> member of ``<name>_t``) of the P-form module ``comp``. ``ring(channel)`` is the number of places in the ring,
    ``objects`` has the C of the objects it calls."""
    blocks = comp.proc_blocks
    if len(blocks) != 1:
        raise ProcError(f"'{comp.name}' is not a P-form module: it needs one process "
                        "that waits in get and put", getattr(comp, "loc", None))
    ports = ports_of(types, comp, channels)
    functions = Functions(types, comp.proc_funcs, f"{name}_fn", objects.of(comp))
    p = _ClusterProcess(name, types, functions, ports, ring)
    members = inputs_of(types, comp)
    p.inputs = inputs_of(types, comp, "l->")
    p._c_names |= {c for _, c in members.values()}      # in the same struct as the locals
    try:
        p.list(blocks[0].body, top=True)
    except ProcError as err:
        if err.loc is None:
            err.loc = blocks[0].loc
        raise
    return list(ports), functions.text() + "\n" + _MODULE.format(
        name=name, params=_params(f"{name}_t", ports, ports), body="\n".join(p.lines),
        runs="".join(f"{x}\n" for x in p.runs),
        inputs="".join(f"    {types.declare(t, c)};      /* input: set it after init */\n"
                       for t, c in members.values()),
        locals="\n".join(f"    {d}" for d in p.declarations())), p.loops, {
            n: c for n, (_, c) in members.items()}
