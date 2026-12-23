"""Packed SystemVerilog types in C.

An integral value is held in the smallest unsigned C type that has room for
it, always masked to its width, also when its type is signed. A packed struct
is a C struct with a member per field (not a packed word: fields are read far
more often than the whole), and has functions to and from its packed value.
"""
import dataclasses as dc
import re
from typing import Dict, List, Mapping, Optional

import zuspec.ir.core as ir

#: The widest value the generated C computes with (``unsigned __int128``).
MAX_BITS = 128

_C_WORDS = frozenset("""
    asm auto bool break case char const continue default do double else enum
    extern false float for goto if inline int long register restrict return
    short signed sizeof static struct switch true typedef typeof union
    unsigned void volatile while linux unix
    """.split())


class ProcError(Exception):
    """Something the C generator does not translate, and where it is.

    ``loc`` is a :class:`zuspec.ir.core.base.Loc`; a caller that knows the
    position fills it in when the place that raised the error did not."""

    def __init__(self, message: str, loc=None):
        super().__init__(message)
        self.message = message
        self.loc = loc

    def __str__(self):
        if self.loc is None:
            return self.message
        return f"{self.loc.file}:{self.loc.line}:{self.loc.pos}: {self.message}"


@dc.dataclass(frozen=True)
class Ty:
    """The type of a value: its width and sign, and for a packed struct its
    name in the :class:`TypeTable`. With ``count`` it is that of an array of
    ``count`` such elements, which is not a value: only an element of it is."""
    width: int
    signed: bool = False
    struct: Optional[str] = None
    count: int = 0

    @property
    def element(self) -> "Ty":
        return Ty(self.width, self.signed, self.struct)


BIT = Ty(1)


def mask(width: int) -> int:
    return (1 << width) - 1


def word(width: int) -> str:
    """The C type a value of ``width`` bits is computed in."""
    if width > MAX_BITS:
        raise ProcError(f"a value of {width} bits: at most {MAX_BITS} are supported")
    return "uint64_t" if width <= 64 else "unsigned __int128"


def store(width: int) -> str:
    """The C type a value of ``width`` bits is stored in."""
    for n in (8, 16, 32):
        if width <= n:
            return f"uint{n}_t"
    return word(width)


def const(value: int, width: int) -> str:
    """``value`` cut to ``width`` bits, as a C constant of ``word(width)``."""
    value &= mask(width)
    if word(width) == "uint64_t":
        return _u64(value)
    hi, lo = value >> 64, value & mask(64)
    if not hi:
        return f"((unsigned __int128){_u64(lo)})"
    return f"(((unsigned __int128){_u64(hi)} << 64) | {_u64(lo)})"


def _u64(value: int) -> str:
    return f"{value}ull" if value < 10 else f"0x{value:x}ull"


def cut(text: str, width: int, have: int) -> str:
    """``text``, an expression of ``word(have)``, cut to its low ``width``
    bits. All bits of the C type count, so ``have`` is only its size."""
    full = 64 if word(have) == "uint64_t" else 128
    return text if width >= full else f"({text} & {const(mask(width), have)})"


def c_ident(name: str) -> str:
    """``name`` as a C identifier: ``p::t`` and ``m.t`` get underscores, a
    word C has a meaning for gets one at its end."""
    name = re.sub(r"[^A-Za-z0-9_]", "_", name.replace("::", "__"))
    if name[:1].isdigit():
        name = "_" + name
    return name + "_" if name in _C_WORDS else name


@dc.dataclass
class CField:
    name: str       #: in the source
    c_name: str
    ty: Ty


@dc.dataclass
class CStruct:
    name: str       #: in the table
    c_name: str
    width: int
    fields: List[CField]    #: the most significant first

    def field(self, name: str) -> Optional[CField]:
        return next((f for f in self.fields if f.name == name), None)


class TypeTable:
    """The types of a design, by name: ``types`` is ``TypeMapper.types`` of
    ``zuspec-fe-sv``. It may grow after the table is made."""

    def __init__(self, types: Mapping[str, ir.DataType]):
        self._types = types
        #: The structs used so far, each after those it has as fields.
        self.structs: Dict[str, CStruct] = {}
        self._c_names: Dict[str, str] = {}

    # ---- types

    def ty(self, t: ir.DataType, hint: str = "anon") -> Ty:
        """The type ``t``. ``hint`` names a struct that has no name."""
        seen = set()
        while isinstance(t, ir.DataTypeRef):
            name = t.ref_name
            if name in seen:
                raise ProcError(f"type '{name}' refers to itself")
            seen.add(name)
            t = self._types.get(name)
            if t is None:
                raise ProcError(f"unknown type '{name}'")
            if isinstance(t, ir.DataTypeStruct):
                return self._struct(t, name)
        if isinstance(t, ir.DataTypeStruct):
            return self._struct(t, t.name or hint)
        if isinstance(t, ir.DataTypeEnum):
            signed = isinstance(t.base_type, ir.DataTypeInt) and t.base_type.signed
            return self._int(t.width, signed)
        if isinstance(t, ir.DataTypeInt):
            return self._int(t.bits, t.signed)
        raise ProcError(f"type {type(t).__name__} is not supported")

    def variable(self, t: ir.DataType, hint: str = "anon") -> Ty:
        """The type of a variable: a type as for :meth:`ty`, or an array of one."""
        if not isinstance(t, ir.DataTypeArray):
            return self.ty(t, hint)
        if t.size < 1:
            raise ProcError(f"array '{hint}' has no fixed size")
        return dc.replace(self.ty(t.element_type, hint), count=t.size)

    @staticmethod
    def _int(width: int, signed: bool) -> Ty:
        if width < 1:
            raise ProcError("an integral type without a width")
        word(width)
        return Ty(width, bool(signed))

    def _struct(self, t: ir.DataTypeStruct, name: str) -> Ty:
        s = self.structs.get(name)
        if s is None:
            if not t.packed:
                raise ProcError(f"struct '{name}' is not packed")
            fields: List[CField] = []
            for f in t.fields:
                c = c_ident(f.name)
                while any(c == g.c_name for g in fields):
                    c += "_"
                try:
                    ty = self.ty(f.datatype, f"{name}.{f.name}")
                except ProcError as e:
                    raise ProcError(f"field '{f.name}' of '{name}': {e.message}", e.loc) from e
                fields.append(CField(f.name, c, ty))
            if not fields:
                raise ProcError(f"struct '{name}' has no fields")
            s = CStruct(name, self._c_name(name), sum(f.ty.width for f in fields), fields)
            self.structs[name] = s
        return Ty(s.width, False, name)

    def _c_name(self, name: str) -> str:
        c = c_ident(name)
        while self._c_names.setdefault(c, name) != name:
            c += "_"
        return c

    # ---- C text

    def store(self, ty: Ty) -> str:
        """The C type of a variable of type ``ty``."""
        return self.structs[ty.struct].c_name if ty.struct else store(ty.width)

    def declare(self, ty: Ty, name: str) -> str:
        """The C declaration of the variable ``name``, without the semicolon."""
        return f"{self.store(ty)} {name}" + (f"[{ty.count}]" if ty.count else "")

    def pack(self, ty: Ty, text: str) -> str:
        """The packed value of the C struct ``text``."""
        return f"{self._packable(ty).c_name}_pack({text})"

    def unpack(self, ty: Ty, text: str) -> str:
        """The C struct for the packed value ``text``, masked to its width."""
        return f"{self._packable(ty).c_name}_unpack({text})"

    def _packable(self, ty: Ty) -> CStruct:
        s = self.structs[ty.struct]
        if s.width > MAX_BITS:
            raise ProcError(f"struct '{s.name}' has {s.width} bits: at most "
                            f"{MAX_BITS} can be used as one value")
        return s

    def declarations(self) -> str:
        """The structs used so far, with their pack and unpack functions."""
        return "\n".join(self._declare(s) for s in self.structs.values())

    def _declare(self, s: CStruct) -> str:
        out = ["typedef struct {"]
        for f in s.fields:
            note = f"{'signed, ' if f.ty.signed else ''}{f.ty.width} bit{'s' * (f.ty.width > 1)}"
            out.append(f"    {self.store(f.ty)} {f.c_name}; /* {note} */")
        out.append(f"}} {s.c_name};\n")
        if s.width > MAX_BITS:
            return "\n".join(out)
        w = word(s.width)
        packs, unpacks, low = [], [], s.width
        for f in s.fields:
            low -= f.ty.width
            v = f"v.{f.c_name}"
            v = f"({w}){self.pack(f.ty, v) if f.ty.struct else v}"
            packs.append(f"({v} << {low})" if low else v)
            v = cut(f"(v >> {low})" if low else "v", f.ty.width, s.width)
            unpacks.append(f"    r.{f.c_name} = {self.unpack(f.ty, v) if f.ty.struct else v};")
        out += [f"static inline {w} {s.c_name}_pack({s.c_name} v) {{",
                "    return " + "\n         | ".join(packs) + ";", "}\n",
                f"static inline {s.c_name} {s.c_name}_unpack({w} v) {{",
                f"    {s.c_name} r;", *unpacks, "    return r;", "}\n"]
        return "\n".join(out)
