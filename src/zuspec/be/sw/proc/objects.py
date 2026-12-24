"""Objects outside a module that its blocks call by name, as C the user writes.

``ir.SharedObject`` is an SV interface instance above the module, with methods
in simulation only. Their bodies are not translated: :meth:`Objects.bind` gives
C functions for all objects of one interface, and the program that uses the
text sets one pointer for each object (:attr:`Objects.pointers`) before the
first call. For an interface with the C type ``T``:

- a function, or a variable that is read: ``R f(T *o, args...)``;
- a task: ``int f(T *o, uint64_t *state, args...)``. It returns 0 while it has
  to wait and is called again later with the same arguments; other than 0, it is
  over. ``*state`` is 0 at the first call and is kept for it until it is over.

Values are unsigned integers of the size :func:`.types.store` gives; a packed
struct is its packed value. An output argument is a pointer to one.

The calls of one process keep their order, also around what it gets and puts.
Calls of different processes have the order of the items between them and no
other: a result that depends on more is the user's responsibility.
"""
import dataclasses as dc
from typing import Dict, List, Mapping, Optional

import zuspec.ir.core as ir

from .types import ProcError, Ty, TypeTable, c_ident, store


@dc.dataclass(frozen=True)
class Binding:
    c_type: str
    functions: Mapping[str, str]
    prefix: Optional[str]


@dc.dataclass(frozen=True)
class Method:
    """A method as C: ``out`` says of each argument whether it is an output."""
    name: str
    function: str
    pointer: str
    is_task: bool
    args: List[Ty]
    out: List[bool]
    returns: Optional[Ty]

    def call(self, args: List[str], state: Optional[str] = None) -> str:
        """The C call; ``args`` has a value for an input, a place for an output."""
        texts = [f"&{a}" if out else f"({store(t.width)}){a}" for a, t, out in zip(args, self.args, self.out)]
        return f"{self.function}({', '.join([self.pointer, *([f'&{state}'] if state else []), *texts])})"


class Objects:
    """The bindings of a program and the pointers to its objects."""

    def __init__(self, types: TypeTable):
        self.types = types
        self._bindings: Dict[str, Binding] = {}
        self._headers: List[str] = []
        #: {path of an object: its pointer in the C text}
        self.pointers: Dict[str, str] = {}
        self._c_types: Dict[str, str] = {}

    def bind(self, api: str, c_type: str, header: Optional[str] = None,
             functions: Mapping[str, str] = {}, prefix: Optional[str] = None) -> None:
        """The C for the objects of the interface ``api``. A method not in
        ``functions`` is ``<prefix>_<method>`` if there is a ``prefix``.
        ``header``: a file to include that declares all that."""
        if api in self._bindings:
            raise ProcError(f"two bindings for '{api}'")
        self._bindings[api] = Binding(c_type, dict(functions), prefix)
        if header and header not in self._headers:
            self._headers.append(header)

    def of(self, comp: ir.DataTypeComponent) -> "ModuleObjects":
        return ModuleObjects(self, comp)

    def method(self, obj: ir.SharedObject, name: str) -> Method:
        f = next((m for m in obj.methods if m.name == name), None)
        if f is None:
            raise ProcError(f"'{obj.name}' has no '{name}'")
        b = self._bindings.get(obj.api)
        if b is None:
            raise ProcError(f"'{obj.name}.{name}': no C is bound to the interface '{obj.api}'")
        c = b.functions.get(name) or (f"{b.prefix}_{name}" if b.prefix else None)
        if c is None:
            raise ProcError(f"'{obj.name}.{name}': the binding of '{obj.api}' has no C function for it")
        args, out = [], []
        for a in f.args.args:
            way = a.direction
            if way not in (None, ir.SignalDirection.INPUT, ir.SignalDirection.OUTPUT):
                raise ProcError(f"'{obj.name}.{name}': argument '{a.arg}' is neither an input nor an output")
            args.append(self._plain(a.datatype))
            out.append(way is ir.SignalDirection.OUTPUT)
        if f.returns is not None and any(out):
            raise ProcError(f"'{obj.name}.{name}' has a result and an output argument")
        return Method(f"{obj.name}.{name}", c, self._pointer(obj, b), bool(f.is_task), args, out,
                      None if f.returns is None else self._plain(f.returns))

    def _plain(self, t) -> Ty:
        ty = self.types.ty(t)
        if ty.count:
            raise ProcError("an array as an argument of an object's method")
        return Ty(ty.width, ty.signed)

    def _pointer(self, obj: ir.SharedObject, b: Binding) -> str:
        if obj.path not in self.pointers:
            c = "zsp_obj_" + c_ident(obj.path)
            while c in self._c_types:
                c += "_"
            self.pointers[obj.path], self._c_types[c] = c, b.c_type
        return self.pointers[obj.path]

    def text(self) -> str:
        return "\n".join([*(f'#include "{h}"' for h in self._headers),
                          *(f"static {t} *{c};     /* set it before the first call */"
                            for c, t in self._c_types.items()), ""])


class ModuleObjects:
    """The objects one module calls, by the name in its calls."""

    def __init__(self, objects: Optional[Objects] = None, comp: Optional[ir.DataTypeComponent] = None):
        self._objects = objects
        self._by_name = {o.name: o for o in comp.shared_objects} if comp else {}

    def __contains__(self, name: str) -> bool:
        return name in self._by_name

    def method(self, name: str, method: str, args) -> Method:
        m = self._objects.method(self._by_name[name], method)
        if len(args) != len(m.args):
            raise ProcError(f"'{m.name}' has {len(m.args)} arguments, called with {len(args)}")
        return m

    def outputs(self, call) -> List[bool]:
        """For each argument of ``call``, as ``port_call`` gives it, whether it is an output."""
        return self.method(*call).out
