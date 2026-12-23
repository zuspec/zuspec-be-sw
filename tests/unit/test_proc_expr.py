"""Expressions as C, compared with Verilator on the same SystemVerilog.

One module has a few hundred wires, each with an expression: some chosen, most
random. Verilator computes them for random and corner inputs into a file; the C
made from the same source computes them again and compares.
"""
import random
import os
import re
import shutil
import subprocess

import pytest

import zuspec.ir.core as ir
from zuspec.be.sw.proc import PRELUDE, ExprEmitter, ProcError, Scope, Ty, TypeTable, selfdet
from zuspec.be.sw.proc.types import cut, mask

pytestmark = [pytest.mark.unit,
              # an escape in a docstring of zuspec-fe-sv's interp/values.py
              pytest.mark.filterwarnings("ignore:.*invalid escape:SyntaxWarning")]

WIDTHS = (1, 3, 8, 13, 31, 32, 33, 64, 65, 100, 128)
STRUCTS = {"in_t": 4, "st_t": 47, "big_t": 121}
VARS = {f"{s}{w}": (w, s == "s") for w in WIDTHS for s in "us"}
RANDOM_WIRES = 400
VECTORS = 600

TYPEDEFS = """
  typedef struct packed {bit x; bit signed [2:0] y;} in_t;
  typedef struct packed {in_t r; bit signed [32:0] short; in_t q; bit [5:0] z;} st_t;
  typedef struct packed {st_t a; bit [69:0] b; in_t c;} big_t;
  typedef enum bit [2:0] {E0, E1, E5 = 5} en_t;
"""

# (width and sign of the target, expression)
# No s64 / -1: Verilator gives 0 for the least value, C and hardware that value.
CHOSEN = """
 16   u8 + u8
 8    (u8 + u8) >> 1
 9    (u8 + u8) >> 1
 40   (u8 + 1) >> 1
 64   s8 + s13
 64   s8 + u13
 128  s64 * s33
 128  s8 * u100
 64   -u8
 64   -s8
 100  ~u33
 100  ~s33
 64   ~u1
 32   {u8 + u8, s3}
 64   16'(u8 + u8)
 64   16'(s8)
 s64  4'(s13)
 64   16'(4'(u8))
 87   87'(8'(s128))
 64   (4'(u8)) + u8
 64   signed'(4'(u8 + u8))
 64   signed'(u8)
 64   unsigned'(s8)
 128  int'(u8) - int'(u13)
 64   s8 < s13
 1    s8 < u13
 1    s100 >= s8
 1    s128 < s64
 1    -s8 > s3
 1    s8 == u13
 1    s8 !== s13
 32   s8 / s3
 32   s8 % s3
 128  s128 / s33
 128  s128 % s33
 128  u128 / u65
 64   u64 % u13
 s64  s64 / (s8 & 8'shfe)
 64   u64 << u8
 64   u64 >> u8
 128  u128 << u13
 128  s8 >> u3
 128  s8 << s3
 64   u64 >> u100
 64   u33 << 40
 33   u33 >> 33
 64   u64 << 64
 64   u1 ? s8 : s13
 64   u1 ? s8 : u13
 128  u1 ? u8 : s128
 32   (u8 > 3 && !u13) || |s33
 1    &u128 | &u8
 1    ^u128
 1    ^s13
 32   ~|u33
 32   {4{s8}}
 128  {3{u33}}
 128  {s1, u100, s3, u8}
 1    u128[u3]
 1    u8[u3]
 1    u8[7]
 100  u128[127:28]
 32   u100[99:68]
 8    u128[u3 +: 8]
 33   u128[u3 * 8 +: 33]
 70   u128[u3 +: 70]
 8    u128[(u3 + 10) -: 8]
 4    s13[u3 +: 4]
 3    {u1, u8}[4:2]
 st_t st
 st_t u1 ? st : st2
 st_t '{r: '{x: u1, y: s3}, short: s13, q: big.c, z: u8}
 st_t '{r: st.r, default: '0}
 st_t '{default: 0}
 in_t '{default: 1}
 st_t u64
 st_t s8
 st_t st_t'(u8 + u8)
 st_t st_t'(s8)
 st_t st_t'(u100)
 st_t u1 ? st_t'{r: st.q, short: 5, q: st.r, z: '1} : st
 big_t '{a: st2, b: u64, c: in_t'(u3)}
 in_t st.r
 47   st
 128  st
 128  big.a.r.y + st.short
 128  s100 + st.r.y
 64   st == st2
 1    st.r == st2.r
 1    big != {st, u64, u8, u1, u1}
 1    st.r == in_t'{x: 1, y: s3}
 64   u8 + st.r
 4    {st.r.x, st.q.y}
 64   en + 1
 64   'h10 + s8
 64   s8 + 5
 64   s8 + 4'sd9
 64   u8 - 'hff_ffff_ffff
 128  s8 + 100'sd77
 8    '1
 8    u8 & ~8'h0f
 1    u8 == '1
"""


def width_of(t):
    return STRUCTS[t] if t in STRUCTS else int(t.lstrip("s"))


class Gen:
    """Random expressions with their width; the widths of parts keep all
    values within 128 bits and all selects within their operand."""

    def __init__(self, seed):
        self.r = random.Random(seed)

    def leaf(self):
        r = self.r
        k = r.randrange(12)
        if k == 0:
            return str(r.choice((0, 1, 2, 7, 100, 2147483647))), 32
        if k == 1:
            w = r.choice(WIDTHS)
            return f"{w}'{r.choice(('h', 'sh'))}{r.getrandbits(w):x}", w
        if k == 2:
            return r.choice((("st.short", 33), ("st.r.y", 3), ("big.b", 70), ("big.a.z", 6), ("en", 3)))
        n = r.choice(list(VARS))
        return n, VARS[n][0]

    def sized(self, d, most=128):
        """An operand of a concatenation."""
        t, w = self.expr(d)
        if w > most or t.isdigit():
            w = self.r.randint(1, most)
            t = f"{w}'({t})"
        return t, w

    def expr(self, d):
        r = self.r
        if d == 0:
            return self.leaf()
        k = r.randrange(14)
        if k < 5:
            (a, wa), (b, wb) = self.expr(d - 1), self.expr(d - 1)
            op = r.choice(['+', '-', '*', '&', '|', '^', '+', '-', '/', '%'])
            if op == "/":
                # An odd dividend, for two faults of Verilator 5.055: x / x is
                # 1 also for x = 0 (x / 0 is 0 otherwise), and the least value
                # of 64 bits / -1 is 0 (it is 2**63: the least value again).
                a, wa = f"({a} | 2'sd1)", max(wa, 2)
            return f"({a} {op} {b})", max(wa, wb)
        if k == 5:
            (a, wa), (b, _) = self.expr(d - 1), self.expr(d - 1)
            b = r.choice((b, str(r.randrange(70)), r.choice(("u3", "s3", "u8"))))
            return f"({a} {r.choice(('<<', '>>'))} {b})", wa
        if k == 6:
            a, w = self.expr(d - 1)
            return f"({r.choice(('~', '-', '+'))}{a})", w
        if k == 7:
            a, w = self.expr(d - 1)
            return f"({r.choice(('!', '&', '|', '^', '~&', '~|'))}{a})", 1
        if k == 8:
            a, b = self.expr(d - 1)[0], self.expr(d - 1)[0]
            return f"({a} {r.choice(('<', '<=', '>', '>=', '==', '!='))} {b})", 1
        if k == 9:
            a, b = self.expr(d - 1)[0], self.expr(d - 1)[0]
            return f"({a} {r.choice(('&&', '||'))} {b})", 1
        if k == 10:
            c, (a, wa), (b, wb) = self.expr(d - 1)[0], self.expr(d - 1), self.expr(d - 1)
            return f"({c} ? {a} : {b})", max(wa, wb)
        if k == 11:
            a, wa = self.sized(d - 1, 100)
            b, wb = self.sized(d - 1, 128 - wa)
            return f"{{{a}, {b}}}", wa + wb
        if k == 12:
            n = r.choice([n for n in VARS if VARS[n][0] > 1])
            w = VARS[n][0]
            if w > 8 and r.random() < .5:
                p = r.randint(1, w - 7)
                return f"{n}[u3 +: {p}]", p
            lo = r.randrange(w)
            hi = r.randrange(lo, w)
            return f"{n}[{hi}:{lo}]", hi - lo + 1
        a, w = self.expr(d - 1)
        if r.random() < .5:
            return f"{r.choice(('signed', 'unsigned'))}'({a})", w
        w = r.randint(1, 128)
        return f"{w}'({a})", w


def wires():
    out = [tuple(line.split(None, 1)) for line in CHOSEN.strip().splitlines()]
    g = Gen(int(os.environ.get("ZSP_EXPR_SEED", "1")))
    while len(out) < len(CHOSEN.strip().splitlines()) + RANDOM_WIRES:
        t, w = g.expr(g.r.randint(1, 4))
        out.append((g.r.choice(("", "s")) + str(g.r.choice((w, g.r.randint(1, 128), 64, 128))), t))
    return out


def sources(ws):
    ins = {**{n: (w, f"bit {'signed ' * s}[{w - 1}:0]") for n, (w, s) in VARS.items()},
           "st": (47, "st_t"), "st2": (47, "st_t"), "big": (121, "big_t"), "en": (3, "en_t")}
    sv = [f"module m(input bit [127:0] in_[{len(ins)}], output bit [127:0] o[{len(ws)}]);", TYPEDEFS]
    for i, (n, (w, t)) in enumerate(ins.items()):
        sv.append(f"  {t} {n}; assign {n} = {t if t in STRUCTS or t == 'en_t' else ''}"
                  f"{chr(39) if t in STRUCTS or t == 'en_t' else ''}(in_[{i}][{w - 1}:0]);")
    for k, (t, e) in enumerate(ws):
        w = width_of(t)
        kind = t if t in STRUCTS else f"bit {'signed ' * (t[0] == 's')}[{w - 1}:0]"
        sv.append(f"  {kind} w{k}; assign w{k} = {e};")
        sv.append(f"  assign o[{k}] = {{{f'{128 - w}{chr(39)}d0, ' if w < 128 else ''}w{k}}};")
    return ins, "\n".join(sv + ["endmodule", ""])


MAIN = """
#include "Vm.h"
#include <cstdio>
#include <random>
int main() {
    std::mt19937 r(1);
    Vm m;
    FILE *f = fopen("ref.bin", "wb");
    static const uint32_t K[8] = {0, ~0u, 1, 0x80000000u, 0, 0, ~0u, 2};
    for (int v = 0; v < @V@; v++) {
        for (int i = 0; i < @I@; i++) {
            int how = v == 0 ? 0 : v == 1 ? 1 : r() % 6;
            for (int j = 0; j < 4; j++) {
                uint32_t x = r();
                if (how < 2) x = how ? ~0u : 0;                        /* 0, -1 */
                else if (how == 2) x = j ? 0 : x & 7;                  /* small */
                else if (how == 3) x = j ? ~0u : x | ~7u;              /* small, negative */
                else if (how == 4) x = K[r() % 8];
                m.in_[i][j] = x;
            }
            fwrite(&m.in_[i][0], 4, 4, f);
        }
        m.eval();
        for (int k = 0; k < @O@; k++) fwrite(&m.o[k][0], 4, 4, f);
    }
    return fclose(f);
}
"""


@pytest.fixture(scope="module")
def design(tmp_path_factory):
    """The wires, what Verilator computed for them, and their IR."""
    pyslang = pytest.importorskip("pyslang")
    pytest.importorskip("zuspec.fe.sv")
    if not shutil.which("verilator"):
        pytest.skip("no Verilator")
    from zuspec.fe.sv.config import SVToZuspecConfig
    from zuspec.fe.sv.error import ErrorReporter
    from zuspec.fe.sv.expr_mapper import ExprMapper
    from zuspec.fe.sv.type_mapper import TypeMapper

    d = tmp_path_factory.mktemp("expr")
    ws = wires()
    ins, sv = sources(ws)
    (d / "m.sv").write_text(sv)
    main = MAIN
    for k, v in (("V", VECTORS), ("I", len(ins)), ("O", len(ws))):
        main = main.replace(f"@{k}@", str(v))
    (d / "main.cpp").write_text(main)

    tree = pyslang.syntax.SyntaxTree.fromText(sv, pyslang.SourceManager(), "m.sv")
    comp = pyslang.ast.Compilation()
    comp.addSyntaxTree(tree)
    errors = [str(x.code) for x in comp.getAllDiagnostics() if x.isError()]
    assert not errors
    cfg, rep = SVToZuspecConfig(), ErrorReporter()
    types = TypeMapper(cfg, rep)
    em = ExprMapper(cfg, rep)
    em.type_fn = types.map_type
    table, names, exprs = TypeTable(types.types), {}, {}
    for s in comp.getRoot().topInstances[0].body:
        if s.name in ins:
            names[s.name] = table.ty(types.map_type(s.type))
        elif s.kind == pyslang.ast.SymbolKind.ContinuousAssign:
            to = s.assignment.left
            m = re.fullmatch(r"w(\d+)", getattr(getattr(to, "symbol", None), "name", ""))
            if m:
                k = int(m[1])
                e = em.map_expression(s.assignment.right)
                assert e is not None, (ws[k], rep.errors[-1].message)
                exprs[k] = (e, table.ty(types.map_type(to.type)))
    assert len(exprs) == len(ws) and list(names) == list(ins)

    r = subprocess.run(["verilator", "--cc", "--exe", "--build", "-j", "2", "-Wno-fatal", "-Wno-lint",
                        "-Wno-style", "-CFLAGS", "-O0", "--top-module", "m", "m.sv", "main.cpp"],
                       cwd=d, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-3000:]
    subprocess.run([d / "obj_dir" / "Vm"], cwd=d, check=True)
    return d, ws, names, exprs, table


class Inputs(Scope):
    def __init__(self, types, names):
        super().__init__(types)
        self.names = names

    def lookup(self, name):
        return (self.names[name], name) if name in self.names else None


def compare(design, emitter, name):
    """The wires that differ, by number, with the first difference."""
    d, ws, names, exprs, table = design
    em = emitter(Inputs(table, names))
    body = []
    for i, (n, t) in enumerate(names.items()):
        v = cut(f"((unsigned __int128)in[{i}])", t.width, 128)
        body.append(f"    {table.store(t)} {n} = {table.unpack(t, v) if t.struct else v};")
    for k, (e, t) in sorted(exprs.items()):
        text = em.assign(e, t)
        body.append(f"    /* {ws[k][1]} */")
        body.append(f"    {{ {table.store(t)} r = {text}; out[{k}] = {table.pack(t, 'r') if t.struct else 'r'}; }}")
    c = "\n".join([PRELUDE, "#include <stdio.h>", "#include <string.h>", table.declarations(),
                   "static void eval(const zsp_u128_t *in, zsp_u128_t *out) {", *body, "}", f"""
int main(void) {{
    static zsp_u128_t in[{len(names)}], ref[{len(ws)}], out[{len(ws)}];
    static char bad[{len(ws)}];
    FILE *f = fopen("ref.bin", "rb");
    int n = 0;
    for (; fread(in, sizeof in, 1, f) == 1; n++) {{
        if (fread(ref, sizeof ref, 1, f) != 1) return 1;
        eval(in, out);
        for (int k = 0; k < {len(ws)}; k++)
            if (ref[k] != out[k] && !bad[k]) {{
                bad[k] = 1;
                printf("%d vector %d: Verilator %016llx%016llx, C %016llx%016llx\\n", k, n,
                    (unsigned long long)(ref[k] >> 64), (unsigned long long)ref[k],
                    (unsigned long long)(out[k] >> 64), (unsigned long long)out[k]);
            }}
    }}
    return n == {VECTORS} ? 0 : 1;
}}
"""])
    (d / f"{name}.c").write_text(c)
    r = subprocess.run(["gcc", "-std=gnu11", "-O1", "-Wall", "-Wno-unused", "-Werror",
                        # about what a random expression says, not how it is written in C
                        "-Wno-tautological-compare", "-Wno-bool-operation", "-Wno-bool-compare", "-Wno-xor-used-as-pow",
                        "-fsanitize=undefined", "-fno-sanitize-recover", "-o", name, f"{name}.c"],
                       cwd=d, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[:3000]
    r = subprocess.run([d / name], cwd=d, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[:3000]
    return {int(x.split()[0]): x for x in r.stdout.splitlines()}


def test_same_as_verilator(design):
    bad = compare(design, ExprEmitter, "good")
    ws = design[1]
    assert not bad, "\n".join(f"{ws[k]}: {x}" for k, x in list(bad.items())[:20])


class NoSign(ExprEmitter):
    """Planted: a signed operand is widened with zeros."""
    def extend(self, text, t, W, S):
        return super().extend(text, t, W, False)


class LostCarry(ExprEmitter):
    """Planted: an operator is computed in its own width, then widened."""
    def _bin(self, e, W, S):
        t = selfdet(e, self.scope)
        return self.extend(super()._bin(e, t.width, t.signed), t, W, S)


@pytest.mark.parametrize("planted, wire", [(NoSign, "s8 + s13"), (LostCarry, "u8 + u8")])
def test_planted_error_is_seen(design, planted, wire):
    bad = compare(design, planted, planted.__name__)
    assert wire in {design[1][k][1] for k in bad}
    assert len(bad) > 10


# ---- without Verilator

N = lambda name: ir.ExprRefLocal(name=name)
K = lambda v, w=0, s=None: ir.ExprConstant(value=v, width=w, signed=s)


def emitter():
    return ExprEmitter(Inputs(TypeTable({}), {
        "x": Ty(8), "i": Ty(32), "j": Ty(4, True), "n": Ty(100), "a": Ty(64), "b": Ty(64), "z": Ty(8)}))


def test_undefined_in_c_and_outside_an_operand(tmp_path):
    """Selects that reach outside the operand read 0 there (Verilator may give
    anything), and so do a shift by any amount and a division by 0."""
    sel = lambda base, w: ir.ExprPartSelect(value=N("x"), base=base, width=w)
    minus = lambda v: ir.ExprBin(lhs=N("i"), op=ir.BinOp.Sub, rhs=K(v))
    div = lambda op: ir.ExprBin(lhs=N("a"), op=op, rhs=N("b"))
    cases = [  # x = 0xa5, i = 1, j = -1, n = 2**99, b = 0
        (sel(minus(3), 4), (0xa5 << 2) & 15),       # x[1 -: 4]
        (sel(minus(9), 4), 0),
        (sel(K(6), 4), 0xa5 >> 6),
        (sel(K(-2), 4), (0xa5 << 2) & 15),
        (sel(K(8), 4), 0),
        (sel(N("j"), 4), (0xa5 << 1) & 15),
        (ir.ExprSubscript(value=N("x"), slice=N("j")), 0),
        (ir.ExprSubscript(value=N("x"), slice=N("a")), 0),
        (ir.ExprBin(lhs=N("a"), op=ir.BinOp.LShift, rhs=N("n")), 0),
        (ir.ExprBin(lhs=N("a"), op=ir.BinOp.RShift, rhs=N("a")), 0),
        (ir.ExprBin(lhs=K(-1 << 63, 64, True), op=ir.BinOp.Div, rhs=K(-1)), 1 << 63),
        (div(ir.BinOp.Div), 0), (div(ir.BinOp.Mod), 0),
    ]
    em = emitter()
    checks = "\n".join(f"    if ({em.assign(e, Ty(64))} != {v & mask(64)}ull) return {k + 1};"
                       for k, (e, v) in enumerate(cases))
    (tmp_path / "t.c").write_text(f"""{PRELUDE}
int main(void) {{
    volatile uint64_t one = 1;
    uint8_t x = 0xa4 + one, j = 14 + one; uint32_t i = one; uint64_t a = ~0ull * one, b = one - 1;
    unsigned __int128 n = (unsigned __int128)one << 99;
{checks}
    return 0;
}}
""")
    subprocess.run(["gcc", "-std=gnu11", "-Wall", "-Werror", "-fsanitize=undefined", "-fno-sanitize-recover",
                    "-o", tmp_path / "t", tmp_path / "t.c"], check=True)
    assert subprocess.run([tmp_path / "t"]).returncode == 0


@pytest.mark.parametrize("e, text", [
    (N("nope"), "unknown name"),
    (ir.ExprConcat(values=[N("n"), N("a")]), "164 bits"),
    (ir.ExprBin(lhs=N("x"), op=ir.BinOp.ARShift, rhs=K(1)), "ARShift"),
    (ir.ExprSubscript(value=N("x"), slice=N("n")), "position of 100 bits"),
    (ir.ExprStructLiteral(default=K(0)), "struct literal"),
    (ir.ExprIn(value=N("x"), container=ir.ExprRangeList(ranges=[])), "ExprIn"),
])
def test_refused_with_position(e, text):
    from zuspec.ir.core.base import Loc
    outer = ir.ExprBin(lhs=e, op=ir.BinOp.Add, rhs=K(1), loc=Loc(file="a.sv", line=7, pos=3))
    with pytest.raises(ProcError, match=rf"^a\.sv:7:3: .*{text}"):
        emitter().assign(outer, Ty(32))


def test_default_for_an_inner_struct_is_refused_unless_0():
    inner = ir.DataTypeStruct(name="i", super=None, packed=True, fields=[
        ir.Field(name="x", datatype=ir.DataTypeInt(bits=2, signed=False))])
    table = TypeTable({"o": ir.DataTypeStruct(name="o", super=None, packed=True, fields=[
        ir.Field(name="i", datatype=inner)])})
    ty, em = table.ty(ir.DataTypeRef(ref_name="o")), ExprEmitter(Scope(table))
    assert em.assign(ir.ExprStructLiteral(default=K(0)), ty) == "((o){ .i = ((i){ .x = 0ull }) })"
    with pytest.raises(ProcError, match="default other than 0"):
        em.assign(ir.ExprStructLiteral(default=K(1)), ty)
