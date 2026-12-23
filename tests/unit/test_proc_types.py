"""Types and expression widths of the process to C generator."""
import subprocess

import pytest

import zuspec.ir.core as ir
from zuspec.ir.core.base import Loc

from zuspec.be.sw.proc import ProcError, Scope, Ty, TypeTable, selfdet
from zuspec.be.sw.proc.types import c_ident, const, store, word

pytestmark = pytest.mark.unit


def I(bits, signed=False):
    return ir.DataTypeInt(bits=bits, signed=signed)


def S(name, *fields, packed=True):
    return ir.DataTypeStruct(name=name, super=None, packed=packed,
                             fields=[ir.Field(name=n, datatype=t) for n, t in fields])


def R(name):
    return ir.DataTypeRef(ref_name=name)


TYPES = {
    "p::in_t": S("p::in_t", ("x", I(1)), ("y", I(3, True))),
    "p::out_t": S("p::out_t", ("r", R("p::in_t")), ("int", I(70)), ("q", R("p::word_t"))),
    "p::word_t": ir.DataTypeInt(name="p::word_t", bits=12, signed=False),
    "p::alias_t": ir.DataTypeRef(name="p::alias_t", ref_name="p::out_t"),
    "p::en_t": ir.DataTypeEnum(name="p::en_t", items={"A": 0}, width=2, base_type=I(2, True)),
    "p::wide_t": S("p::wide_t", ("a", I(100)), ("b", I(100))),
    "p::loop_t": ir.DataTypeRef(name="p::loop_t", ref_name="p::loop_t"),
    "p::open_t": S("p::open_t", ("a", I(1)), packed=False),
    "p::far_t": S("p::far_t", ("a", R("p::gone_t"))),
}


class Names(Scope):
    def __init__(self, **names):
        super().__init__(TypeTable(TYPES))
        self.names = {n: self.types.ty(t) for n, t in names.items()}

    def lookup(self, name):
        return (self.names[name], name) if name in self.names else None


def scope():
    return Names(u8=I(8), s8=I(8, True), s16=I(16, True), b=I(1), st=R("p::out_t"),
                 st2=R("p::alias_t"), en=R("p::en_t"))


N = lambda name: ir.ExprRefLocal(name=name)
K = lambda v, w=0, s=None: ir.ExprConstant(value=v, width=w, signed=s)
B = lambda a, op, b: ir.ExprBin(lhs=a, op=op, rhs=b)
Op, U = ir.BinOp, ir.UnaryOp


@pytest.mark.parametrize("e, ty", [
    (K(5), Ty(32, True)),
    (K(5, 0, False), Ty(32)),
    (K((1 << 40) - 1, 0, False), Ty(40)),
    (K(-7, 4, True), Ty(4, True)),
    (K(7, 4), Ty(4)),
    (N("en"), Ty(2, True)),
    (B(N("s8"), Op.Add, N("s16")), Ty(16, True)),
    (B(N("s16"), Op.Add, N("u8")), Ty(16)),
    (B(N("u8"), Op.Add, K(1)), Ty(32)),
    (B(N("s8"), Op.RShift, N("s16")), Ty(8, True)),
    (B(N("u8"), Op.LShift, K(1)), Ty(8)),
    (ir.ExprUnary(op=U.USub, operand=N("s8")), Ty(8, True)),
    (ir.ExprUnary(op=U.Not, operand=N("s8")), Ty(1)),
    (ir.ExprUnary(op=U.XorReduce, operand=N("s8")), Ty(1)),
    (ir.ExprConcat(values=[N("s8"), N("st")]), Ty(94)),
    (ir.ExprReplicate(count=3, value=N("s8")), Ty(24)),
    (ir.ExprPartSelect(value=N("s8"), base=K(1), width=4), Ty(4)),
    (ir.ExprSubscript(value=N("s8"), slice=K(1)), Ty(1)),
    (ir.ExprAttribute(value=ir.ExprAttribute(value=N("st"), attr="r"), attr="y"), Ty(3, True)),
    (ir.ExprIfExp(test=N("b"), body=N("st"), orelse=N("st2")), Ty(86, False, "p::out_t")),
    (ir.ExprIfExp(test=N("b"), body=N("s8"), orelse=N("s16")), Ty(16, True)),
    (ir.ExprIfExp(test=N("b"), body=ir.ExprStructLiteral(default=K(0)), orelse=N("st")),
     Ty(86, False, "p::out_t")),
    (ir.ExprCast(target_type=I(4, True), value=N("u8")), Ty(4, True)),
    (ir.ExprCompare(left=N("s8"), ops=[ir.CmpOp.Lt], comparators=[N("s16")]), Ty(1)),
])
def test_self_determined_type(e, ty):
    assert selfdet(e, scope()) == ty


@pytest.mark.parametrize("bad, text", [
    (N("nope"), "unknown name 'nope'"),
    (ir.ExprIn(value=N("u8"), container=ir.ExprRangeList(ranges=[])), "ExprIn"),
    (B(N("s8"), Op.ARShift, K(1)), "ARShift"),
    (ir.ExprStructLiteral(default=K(0)), "struct literal"),
    (ir.ExprCall(func=N("f")), "call"),
    (ir.ExprAttribute(value=N("st"), attr="zz"), "'zz'"),
    (ir.ExprAttribute(value=N("u8"), attr="x"), "'x'"),
    (ir.ExprCast(target_type=R("p::gone_t"), value=N("u8")), "unknown type 'p::gone_t'"),
])
def test_refusal_has_the_innermost_known_position(bad, text):
    outer = B(bad, Op.Add, K(1))
    outer.loc = Loc(file="a.sv", line=7, pos=3)
    with pytest.raises(ProcError) as err:
        selfdet(outer, scope())
    assert str(err.value).startswith("a.sv:7:3: ") and text in str(err.value)
    bad.loc = Loc(file="a.sv", line=8, pos=1)
    with pytest.raises(ProcError, match=r"^a\.sv:8:1: "):
        selfdet(outer, scope())


@pytest.mark.parametrize("name, text", [
    ("p::loop_t", "refers to itself"),
    ("p::open_t", "not packed"),
    ("p::far_t", "field 'a' of 'p::far_t': unknown type 'p::gone_t'"),
])
def test_type_refused(name, text):
    with pytest.raises(ProcError, match=text):
        TypeTable(TYPES).ty(R(name))
    with pytest.raises(ProcError, match="129 bits"):
        TypeTable(TYPES).ty(I(129))


def test_c_types_and_constants():
    assert [store(w) for w in (1, 8, 9, 17, 33, 64, 65)] == [
        "uint8_t", "uint8_t", "uint16_t", "uint32_t", "uint64_t", "uint64_t", "unsigned __int128"]
    assert word(1) == "uint64_t"
    assert const(-1, 4) == "0xfull"
    assert const(1 << 64, 65) == "(((unsigned __int128)1ull << 64) | 0ull)"
    assert c_ident("p::t") == "p__t" and c_ident("m.t") == "m_t" and c_ident("int") == "int_"


def test_two_names_do_not_become_one():
    t = {n: S(n, ("a", I(1))) for n in ("a::b", "a__b")}
    table = TypeTable(t)
    names = {table.store(table.ty(R(n))) for n in t}
    assert len(names) == 2


def test_wide_struct_is_declared_but_not_packed():
    table = TypeTable(TYPES)
    ty = table.ty(R("p::wide_t"))
    assert ty.width == 200
    assert "_pack" not in table.declarations()
    with pytest.raises(ProcError, match="200 bits"):
        table.pack(ty, "x")


def test_pack_and_unpack_run(tmp_path):
    table = TypeTable(TYPES)
    ty = table.ty(R("p::alias_t"))
    c = table.store(ty)
    text = table.declarations()
    assert text.index("} p__in_t;") < text.index(f"}} {c};")
    (tmp_path / "t.c").write_text(f"""#include <stdint.h>
{text}
int main(void) {{
    {c} v = {{ .r = {{ .x = 1, .y = 5 }}, .int_ = ((unsigned __int128)0x2a << 64) | 7, .q = 0xabc }};
    unsigned __int128 p = {table.pack(ty, 'v')};
    unsigned __int128 x = ((unsigned __int128)0xd << 82)
        | ((((unsigned __int128)0x2a << 64) | 7) << 12) | 0xabc;
    {c} u = {table.unpack(ty, 'p')};
    if (p != x) return 1;
    if (u.r.x != 1 || u.r.y != 5 || u.int_ != v.int_ || u.q != 0xabc) return 2;
    return 0;
}}
""")
    subprocess.run(["gcc", "-std=gnu11", "-Wall", "-Werror", "-o", tmp_path / "t", tmp_path / "t.c"],
                   check=True)
    subprocess.run([tmp_path / "t"], check=True)
