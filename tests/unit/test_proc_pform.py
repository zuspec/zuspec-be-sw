"""P-form processes as C coroutines: small modules read by zuspec-fe-sv, built
with gcc against zuspec-rt-core and run."""
import random
import subprocess

import pytest

pyslang = pytest.importorskip("pyslang")
pytest.importorskip("zuspec.fe.sv")
import zuspec.rt.core as rt
from zuspec.be.sw.proc import PformProgram, ProcError
from zuspec.fe.sv.config import SVToZuspecConfig
from zuspec.fe.sv.error import ErrorReporter
from zuspec.fe.sv.module_mapper import ModuleMapper
from zuspec.fe.sv.type_mapper import TypeMapper

RV_IF = """
interface rv_if #(type T = logic) (input logic clk, input logic rst);
  logic valid, ready; T data;
  task automatic get(output T d); @(posedge clk); d = data; endtask
  task automatic put(input T d); @(posedge clk); data <= d; endtask
  modport cons (input clk, rst, valid, data, output ready, import get);
  modport prod (input clk, rst, ready, output valid, data, import put);
endinterface
package tp;
  typedef struct packed { logic [7:0] a; logic [3:0] n; } desc_t;
  typedef struct packed { logic [99:0] w; logic l; } wide_t;
endpackage
"""

#: The source feeds the numbers from the command line, the sink prints.
MAIN = """
#include <stdio.h>
#include <stdlib.h>
#include "zsp_alloc.h"
static IN in; static OUT out;
static int argn; static char **argv_;
static zsp_frame_t *task(zsp_timebase_t *tb, zsp_thread_t *th, int idx, va_list *a, zsp_task_func f) {
    (void)a; (void)tb;
    if (idx) return th->leaf;
    zsp_frame_t *r = zsp_timebase_alloc_frame(th, 8, f); r->idx = 1; return r; }
static zsp_frame_t *source(zsp_timebase_t *tb, zsp_thread_t *th, int idx, va_list *a) {
    static int i = 1;
    zsp_frame_t *r = task(tb, th, idx, a, source);
    if (idx) {
        while (i < argn && in.n < sizeof(in.q) / sizeof(in.q[0])) {
            uint64_t v = strtoull(argv_[i++], 0, 0);
            in.q[in.w] = FROM(v); IN_push(tb, &in); }
        if (i < argn) in.putter = th;
        th->flags |= ZSP_THREAD_FLAGS_BLOCKED; }
    return r; }
static zsp_frame_t *sink(zsp_timebase_t *tb, zsp_thread_t *th, int idx, va_list *a) {
    zsp_frame_t *r = task(tb, th, idx, a, sink);
    if (idx) {
        while (out.n) { printf("%llu\\n", (unsigned long long)TO(out.q[out.r])); OUT_pop(tb, &out); }
        out.getter = th; th->flags |= ZSP_THREAD_FLAGS_BLOCKED; }
    return r; }
int main(int c, char **v) {
    zsp_alloc_t al; zsp_timebase_t tb; eng_ports_t p = {.i = &in, .o = &out};
    argn = c; argv_ = v;
    zsp_alloc_malloc_init(&al); zsp_timebase_init(&tb, &al, ZSP_TIME_NS);
    zsp_timebase_thread_create(&tb, eng, 0, &p);
    zsp_timebase_thread_create(&tb, sink, 0);
    zsp_timebase_thread_create(&tb, source, 0);
    while (zsp_timebase_run(&tb)) ;
    return 0; }
"""

#: An object above the module, for simulation only. The C is not made from the
#: bodies, which are empty here.
BOARD = """
interface board (input logic clk);
  int now;
  tp::desc_t last;
  function automatic void add(input bit [7:0] by); endfunction
  function automatic bit signed [3:0] low(input bit signed [7:0] v); return 0; endfunction
  function automatic tp::desc_t swap(input tp::desc_t d); return d; endfunction
  function automatic void split(input bit [7:0] v, output bit [3:0] hi, output bit [7:0] lo); endfunction
  function automatic bit both(output bit v); return 0; endfunction
  task automatic pause(input int until_, output bit [31:0] at); endtask
endinterface
"""
#: The user's C for it. Each call is a line in the file ``log``; ``now`` is one
#: more at each look, and a pause ends when it has been asked ``PAUSE`` times.
BOARD_H = """
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#define PAUSE 5
typedef struct { uint32_t now, last, until; } board_t;
static FILE *board_log;
#define LOG(...) (board_log = board_log ? board_log : fopen("@LOG@", "w"), fprintf(board_log, __VA_ARGS__))
static inline uint32_t board_now(board_t *o) { LOG("now\\n"); return ++o->now; }
static inline uint16_t board_last(board_t *o) { LOG("last\\n"); return o->last; }
static inline void board_add(board_t *o, uint8_t by) { (void)o; LOG("add %u\\n", by); }
static inline uint8_t board_low(board_t *o, uint8_t v) { (void)o; LOG("low %u\\n", v); return v & 15; }
static inline uint16_t board_swap(board_t *o, uint16_t d) {      /* {a, n} -> {n, a} */
    LOG("swap %u\\n", d); return o->last = (d << 8 | d >> 4) & 0xfff; }
static inline void board_split(board_t *o, uint8_t v, uint8_t *hi, uint8_t *lo) {
    (void)o; LOG("split %u\\n", v); *hi = v >> 4; *lo = v & 15; }
static inline int board_pause(board_t *o, uint64_t *state, uint32_t until, uint32_t *at) {
    if (!*state) { LOG("pause %u\\n", until); o->until = until; }
    if (o->until != until) abort();
    if (++*state < PAUSE) return 0;
    LOG("over\\n"); *at = until + 1; return 1; }
"""


def board(d):
    """Writes the C of the object to the folder ``d``: how to bind it."""
    (d / "board.h").write_text(BOARD_H.replace("@LOG@", str(d / "log")))
    return dict(c_type="board_t", header="board.h", prefix="board")


def set_objects(prog):
    """C statements that give each pointer an object of its own."""
    return " ".join(f"{{ static board_t b; {p} = &b; }}" for p in prog.objects.pointers.values())


def generate(body, ti="logic [7:0]", to="logic [7:0]", caps=(1, 1), extra="", bind=None, plain="", pins=""):
    """The program for a module with the always body ``body``, which can call
    the object ``score``; ``bind``: the C for it."""
    src = f"""
module eng (input logic clk, input logic rst, rv_if.cons i, rv_if.prod o{plain});
  import tp::*;
{extra}
  always begin
{body}
  end
endmodule
module top (input logic clk, input logic rst);
  import tp::*;
  rv_if #(.T({ti})) a (.clk(clk), .rst(rst));
  rv_if #(.T({to})) b (.clk(clk), .rst(rst));
  board score (.clk(clk));
  eng u (.clk(clk), .rst(rst), .i(a.cons), .o(b.prod){pins});
endmodule
"""
    c, sm = pyslang.ast.Compilation(), pyslang.SourceManager()
    for text, name in ((RV_IF + BOARD, "rv_if.sv"), (src, "m.sv")):
        c.addSyntaxTree(pyslang.syntax.SyntaxTree.fromText(text, sm, name))
    errs = [d for d in c.getAllDiagnostics() if d.isError()]
    assert not errs, pyslang.DiagnosticEngine.reportAll(c.sourceManager, errs)
    top = next(t for t in c.getRoot().topInstances if t.name == "top")
    types = TypeMapper(SVToZuspecConfig(), ErrorReporter())
    mm = ModuleMapper(types.map_type, inputs=bool(plain))
    comp = mm.map(next(m for m in top.body if m.name == "u"))
    assert comp is not None, [str(e) for e in mm.reporter.errors]
    p = PformProgram(types.types)
    chans = {e.name: p.channel(e.api_params["T"], n) for e, n in zip(comp.api_endpoints, caps)}
    if bind is not None:
        p.objects.bind("board", **bind)
    p.process("eng", comp, chans)
    return p, chans


def run(tmp_path, items, *args, values="", **kw):
    p, ch = generate(*args, **kw)
    unpack, pack = "(v)", "(v)"
    if ch["i"].item.struct:
        unpack = p.types.unpack(ch["i"].item, "v")
    if ch["o"].item.struct:
        pack = p.types.pack(ch["o"].item, "v")
    text = p.text() + f"#define FROM(v) {unpack}\n#define TO(v) {pack}\n" + MAIN
    text = text.replace("argn = c;", set_objects(p) + values + " argn = c;")
    for name, c in (("IN", ch["i"]), ("OUT", ch["o"])):
        text = text.replace(f"{name}_p", f"{c.c_name}_p").replace(f"static {name} ", f"static {c.c_name} ")
    (tmp_path / "m.c").write_text(text)
    r = subprocess.run(["gcc", "-Wall", "-Werror", "-g", "-fsanitize=undefined,address",
                        "-fno-sanitize-recover=all", "-I", rt.include_dir(), "m.c",
                        *map(str, rt.source_files()), "-o", "m", "-lm"],
                       cwd=tmp_path, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-3000:]
    r = subprocess.run([tmp_path / "m", *map(str, items)], capture_output=True, text=True,
                       timeout=20, env={"ASAN_OPTIONS": "detect_leaks=0"})
    assert r.returncode == 0, r.stderr[-3000:]
    return [int(x) for x in r.stdout.split()]


@pytest.mark.parametrize("caps", [(1, 1), (3, 1), (1, 3), (2, 5)])
def test_waits_at_every_depth(tmp_path, caps):
    body = """
    desc_t d; logic [7:0] x, y;
    i.get(d);
    x = d.a;
    if (d.n[0]) o.put(8'd255);
    else begin
      while (x != 0) begin
        for (int k = 0; k < 16; k++) begin
          if (k >= int'(d.n)) break;
          if (k == 1) continue;
          if (k == 5) break;
          o.put(x + 8'(k));
        end
        x--;
      end
      i.get(d);
      o.put(d.a);
    end"""
    items = [(3, 4), (77, 0), (9, 1), (2, 8), (5, 5), (0, 2), (44, 0)]
    want, it = [], iter(items)
    for a, n in it:
        if n & 1:
            want.append(255)
            continue
        want += [x + k for x in range(a, 0, -1) for k in range(min(n, 5)) if k != 1]
        want.append(next(it)[0])
    got = run(tmp_path, [a << 4 | n for a, n in items], body, ti="desc_t", caps=caps)
    assert got == want


RUNS = """
    desc_t d; logic [7:0] sum; int k; logic odd;
    i.get(d);
    sum = 0; k = 0; odd = 0;
    while (k < int'(d.n)) begin
      desc_t x; logic [7:0] y;
      k++;
      if (odd || k == 1) i.get(x); else begin x = d; x.a = 8'd3; end
      odd = !odd;
      if (x.n == 4'd15) break;
      if (x.n == 4'd14) continue;
      y = 0;
      for (int j = 0; j < 9; j++) begin if (j == int'(x.n)) break; y += x.a; end
      o.put(y);
      if (x.n[0]) o.put(8'(k));
      sum += y;
    end
    o.put(sum ^ 8'(k) ^ {7'd0, odd});"""


def runs_model(items):
    it, out = iter(items), []
    for a, n in it:
        s = k = odd = 0
        while k < n:
            k += 1
            x = next(it) if odd or k == 1 else (3, n)
            odd ^= 1
            if x[1] == 15:
                break
            if x[1] == 14:
                continue
            y = x[0] * min(x[1], 9) & 255
            out += [y, k] if x[1] & 1 else [y]
            s = s + y & 255
        out.append(s ^ k ^ odd)
    return out


@pytest.mark.parametrize("caps", [(1, 1), (3, 8), (4, 7), (4, 8), (5, 9), (64, 64)])
def test_runs(tmp_path, caps):
    """A loop with a break, a continue, gets and puts that not every round
    does, and a loop in it: the same for each number of places."""
    rng = random.Random(1)
    items = []
    for _ in range(60):
        n = rng.randrange(14)
        items.append((rng.randrange(256), n))
        items += [(rng.randrange(256), rng.choice([15, 14, 1, 2, 5, 8, 9, 12])) for _ in range(n)]
    while True:                         # as many items as the module takes
        try:
            want = runs_model(items)
            break
        except StopIteration:
            items.pop()
    assert len(want) > 100
    p, _ = generate(RUNS, ti="desc_t", caps=caps)
    assert [bool(l.why) for l in p.loops] == [caps[0] < 4 or caps[1] < 8]
    assert ("eng_run0" in p.text()) == (not p.loops[0].why)
    assert run(tmp_path, [a << 4 | n for a, n in items], RUNS, ti="desc_t", caps=caps) == want


def test_a_run_is_long(tmp_path):
    """With room, the rounds are done in runs and not one by one."""
    p, ch = generate("""    logic [7:0] n, v; i.get(n);
    while (n != 0) begin i.get(v); o.put(v); n--; end""", caps=(64, 64))
    a, b = ch["i"].c_name, ch["o"].c_name
    (tmp_path / "m.c").write_text(p.text() + f"""
#include <stdio.h>
int main(void) {{
    static {a} i; static {b} o; eng_ports_t io = {{.i = &i, .o = &o}};
    eng_frame_t l = {{.io = &io, .n = 100}}; (void)eng;
    i.r = 60; i.w = 50; i.n = 54;
    int x = eng_run0(0, &l); printf("%d %d %u %u\\n", x, l.n, i.n, o.n);
    x = eng_run0(0, &l); printf("%d %d %u %u\\n", x, l.n, i.n, o.n);
    x = eng_run0(0, &l); printf("%d %d %u %u\\n", x, l.n, i.n, o.n);
    return 0; }}""")
    r = subprocess.run(["gcc", "-Wall", "-Werror", "-I", rt.include_dir(), "m.c",
                        *map(str, rt.source_files()), "-o", "m", "-lm"],
                       cwd=tmp_path, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-3000:]
    r = subprocess.run([tmp_path / "m"], capture_output=True, text=True)
    assert r.stdout.split("\n")[:3] == ["1 96 50 4", "1 46 0 54", "0 46 0 54"]


@pytest.mark.parametrize("body, caps, why", [
    ("    logic [7:0] v; i.get(v); o.put(v);", (4, 4), [None]),
    ("    logic [7:0] v; for (int k = 0; k < 4; k++) begin i.get(v); o.put(v); end", (4, 4), ["for loop"]),
    ("    logic [7:0] v; v = 1; while (v != 0) begin i.get(v); o.put(v); end", (4, 1), ["'o'"]),
    ("    logic [7:0] v; v = 1; while (v != 0) begin i.get(v); o.put(v); end", (4, 4), [None]),
])
def test_loops_are_reported(body, caps, why):
    p, _ = generate(body, caps=caps)
    assert len(p.loops) == len(why)
    for l, w in zip(p.loops, why):
        assert l.loc.line and (w in l.why if w else l.why is None), str(l)


def test_push_hook(tmp_path):
    """ZSP_ON_PUSH sees each item of each channel as it enters, and is not
    needed (the other tests do not define it)."""
    p, ch = generate("    logic [7:0] v; i.get(v); o.put(v + 8'd1);", caps=(1, 2))
    a, b = ch["i"].c_name, ch["o"].c_name
    (tmp_path / "m.c").write_text(
        "#include <stdio.h>\n#include <stdint.h>\n#define ZSP_ON_PUSH(c, p) printf(\"%d\\n\", *(const uint8_t *)(p))\n"
        + p.text() + f"""
int main(void) {{
    static {a} i; static {b} o; zsp_timebase_t *tb = 0; (void)eng;
    i.q[i.w] = 7; {a}_push(tb, &i); {a}_pop(tb, &i);
    o.q[o.w] = 8; {b}_push(tb, &o); o.q[o.w] = 9; {b}_push(tb, &o); {b}_pop(tb, &o);
    return 0; }}""")
    r = subprocess.run(["gcc", "-Wall", "-Werror", "-I", rt.include_dir(), "m.c",
                        *map(str, rt.source_files()), "-o", "m", "-lm"],
                       cwd=tmp_path, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-3000:]
    r = subprocess.run([tmp_path / "m"], capture_output=True, text=True)
    assert r.stdout.split() == ["7", "8", "9"]


def test_state_and_targets(tmp_path):
    """Locals keep their value; fields, bits and parts of a value are set,
    what falls outside is dropped."""
    body = """
    desc_t d; logic [15:0] v; logic [7:0] n; logic [15:0] sum;
    i.get(n);
    v = 16'hffff; v[n] = 0; o.put(v);
    v = 0; v[n +: 4] = 4'hf; o.put(v);
    v = 0; v[7 -: 4] = n[3:0]; o.put(v);
    i.get(d.a); d.n = 4'(n); d.a[0] = 1; o.put(16'(d));
    sum += 16'(n); sum <<= 1; o.put(sum);
    for (int k = 6; k >= 0; k -= 3) o.put(16'(k));
    for (logic [31:0] k = 1; k <= 32'd2; k++) o.put(16'(k));"""
    want, total = [], 0
    for n in (3, 14, 15, 16, 200):
        a = n ^ 0x5a
        total = (total + n) * 2 & 0xffff
        want += [0xffff & ~(1 << n), 0xf << n & 0xffff, (n & 15) << 4,
                 (a | 1) << 4 | n & 15, total, 6, 3, 0, 1, 2]
    items = [x for n in (3, 14, 15, 16, 200) for x in (n, n ^ 0x5a)]
    assert run(tmp_path, items, body, to="logic [15:0]") == want


def test_wide_items_are_aligned(tmp_path):
    body = """
    wide_t t; logic [99:0] s; logic [7:0] n;
    i.get(n);
    s = {s[91:0], n}; t.w = s; t.l = n[0];
    o.put(t.w[8 +: 8] ^ 8'(t.l));"""
    assert run(tmp_path, [4, 7, 9, 2], body, extra="logic [2:0] pad;") == [0, 5, 6, 9]


def test_locals_in_loops(tmp_path):
    body = """
    logic [7:0] n;
    i.get(n);
    for (int k = 0; k < 2; k++) o.put(8'(k));
    for (int k = 5; k < 7; k++) begin
      logic [7:0] t;
      if (n[0]) t = n; else t = 1;
      o.put(t + 8'(k));
    end"""
    assert run(tmp_path, [3, 4], body) == [0, 1, 8, 9, 0, 1, 6, 7]


@pytest.mark.parametrize("body, line, text", [
    ("logic [7:0] n;\n i.get(n);\n while (1) n++;", 8, "without a wait"),
    ("logic [7:0] n;\n i.get(n);\n if (n[0]) begin\n logic [7:0] t;\n o.put(t);\n end",
     10, "'t' may be read before it has a value"),
    ("int k; logic [7:0] n;\n k = 9; i.get(n);\n for (int k = 0; k < 2; k++) o.put(n);\n o.put(8'(k));",
     9, "'k' is declared more than once"),
    ("logic [7:0] n;\n i.get(n);\n if (n[0]) begin\n int n;\n n = 1;\n end\n o.put(n);",
     9, "'n' is declared more than once"),
    ("logic [7:0] n; desc_t d;\n i.get(n);\n d[3:0] = 1;\n o.put(n);", 8, "bits of a struct"),
])
def test_refused_with_position(body, line, text):
    with pytest.raises(ProcError) as e:
        generate(body)
    assert text in str(e.value)
    assert str(e.value).startswith(f"m.sv:{line}:"), str(e.value)


FUNCS = """
  function automatic logic [3:0] ones(logic [7:0] v);
    logic [3:0] n;
    n = 0;
    for (int k = 0; k < 8; k++) if (v[k]) n = n + 1;
    return n;
  endfunction
  function automatic logic [7:0] pick(logic [3:0] v, logic signed [3:0] s);
    if (v == 15) return 8'hff;
    else if (s < 0) return ones({4'h0, v}) + 8'd100;
    return ones({v, v});
  endfunction
  function automatic desc_t both(desc_t d);
    d.a = pick(d.a, d.n);
    d.n = ones(d.a);
    return d;
  endfunction
"""


def test_functions(tmp_path):
    """Calls in a chain; arguments and results get the width and sign that is
    declared; a changed argument is the function's own."""
    body = """
    desc_t d, e;
    i.get(d);
    e = both(d);
    o.put(e.a);
    o.put(8'(e.n) + ones(d.a));"""

    def ones(v):
        return bin(v).count("1")

    items, want = [], []
    for a in (0x00, 0x37, 0x2f, 0xa1, 0xff):
        for n in (0, 7, 8, 15):
            items.append(a << 4 | n)
            v = a & 15
            r = 255 if v == 15 else ones(v) + 100 if n > 7 else 2 * ones(v)
            want += [r, ones(r) + ones(a)]
    assert run(tmp_path, items, body, "desc_t", extra=FUNCS) == want


@pytest.mark.parametrize("func, line, text", [
    ("if (a > 3) return 1;", 4, "'f' can end without a return"),
    ("if (a == 0) return 0;\n return f(a - 1);", 6, "'f' calls itself"),
    ("return a + g(a);", 7, "'f' calls itself"),
    ("return a + st;", 5, "'st'"),
    ("logic [7:0] t;\n if (a[0]) t = 1;\n return t;", 7, "'t' may be read before"),
    ("while (1) a++;\n return a;", 5, "without a wait"),
])
def test_functions_refused_with_position(func, line, text):
    extra = f"""  logic [7:0] st; function automatic logic [7:0] f(logic [7:0] a);
{func}
  endfunction
  function automatic logic [7:0] g(logic [7:0] a); return f(a); endfunction"""
    with pytest.raises(ProcError) as e:
        generate("logic [7:0] n; i.get(n); st = f(n); o.put(st);", extra=extra)
    assert text in str(e.value)
    assert str(e.value).startswith(f"m.sv:{line}:"), str(e.value)


def test_channel_without_room_is_refused():
    with pytest.raises(ProcError, match="holds no item"):
        generate("logic [7:0] n; i.get(n); o.put(n);", caps=(0, 1))


def log(d):
    return (d / "log").read_text().splitlines()


OBJECT = """
    desc_t d, e; bit [31:0] t; logic [7:0] v;
    i.get(d);
    score.add(d.a + 8'd1);
    e = score.swap(d);
    o.put(e.a);
    e.a = 0;
    e = score.last;
    o.put(8'(e.n));
    score.pause(score.now + 2, t);
    o.put(8'(t));
    score.split(d.a, e.n, v);
    o.put({e.n, v[3:0]} ^ 8'hff);
    o.put(8'(score.low(d.a)));
    o.put(8'(half(d)));"""
OBJECT_FUNC = """
  function automatic logic signed [7:0] half(desc_t d);
    return score.low(d.a + 8'd1) * 8'sd3;
  endfunction"""


def object_model(items):
    """(what the module sends, the calls)"""
    def low(v):
        return (v & 15) - (v & 8) * 2
    out, calls = [], []
    for k, (a, n) in enumerate(items):
        d, b = a << 4 | n, a + 1 & 255
        s = (d << 8 | d >> 4) & 0xfff
        out += [s >> 4, s & 15, k + 1 + 2 + 1, a ^ 255, low(a) & 255, low(b) * 3 & 255]
        calls += [f"add {b}", f"swap {d}", "last", "now", f"pause {k + 3}", "over", f"split {a}",
                  f"low {a}", f"low {b}"]
    return out, calls


OBJECT_ITEMS = [(a, n) for a in (0, 0x35, 0x9c, 0xff) for n in (0, 6, 15)]


@pytest.mark.parametrize("caps", [(1, 1), (3, 8)])
def test_object(tmp_path, caps):
    """All kinds of calls: each is done once and in the order of the source,
    also where a put after it has to wait."""
    want, calls = object_model(OBJECT_ITEMS)
    assert run(tmp_path, [a << 4 | n for a, n in OBJECT_ITEMS], OBJECT, "desc_t", caps=caps,
               extra=OBJECT_FUNC, bind=board(tmp_path)) == want
    assert log(tmp_path) == calls


@pytest.mark.parametrize("expr, want", [
    ("score.low(n) + score.low(8'd3)", lambda v: v + 3),
    ("-score.low(n)", lambda v: -v),
    ("8'(score.low(n)) * 8'd3", lambda v: v * 3),
    ("score.low(n) / 4'sd3", lambda v: abs(v) // 3 * (1 if v > 0 else -1)),
    ("8'd100 / 8'(score.low(n) | 4'sd1)", lambda v: 100 // ((v | 1) & 255)),
    ("8'd100 % 8'(score.low(n) | 4'sd1)", lambda v: 100 % ((v | 1) & 255)),
    ("8'd129 >> score.low(n)", lambda v: 129 >> (v & 15)),
    ("8'd3 << score.low(n)", lambda v: 3 << (v & 15)),
    ("{2{score.low(n)}}", lambda v: (v & 15) * 17),
    ("{score.low(n), 1'b1}", lambda v: (v & 15) * 2 + 1),
    ("8'(^score.low(n)) + 8'd4", lambda v: bin(v & 15).count("1") % 2 + 4),
    ("8'(&score.low(n))", lambda v: v == -1),
    ("score.low(n) < 0 ? 8'd7 : 8'd9", lambda v: 7 if v < 0 else 9),
])
def test_a_call_in_an_expression_is_done_once(tmp_path, expr, want):
    items = [0, 3, 5, 0x18, 0x2d, 0xff]
    got = run(tmp_path, items, f"logic [7:0] n;\n i.get(n);\n o.put({expr});", bind=board(tmp_path))
    assert got == [want((v & 15) - (v & 8) * 2) & 255 for v in items]
    assert [c for c in log(tmp_path) if c != "low 3"] == [f"low {v}" for v in items if v != 3]
    assert log(tmp_path).count("low 3") == 1 + expr.count("low(8'd3)") * len(items)


OBJECT_LOOP = """
    logic [7:0] n, v; i.get(n);
    while (n != 0) begin
      i.get(v);
      score.add(v);
      o.put(8'(score.low(v)));
      n--;
    end"""


@pytest.mark.parametrize("caps, is_run", [((1, 1), False), ((8, 8), True), ((64, 5), True)])
def test_object_in_a_run(tmp_path, caps, is_run):
    items, want, calls = [], [], []
    for n in (1, 30, 0, 7):
        vs = [(n * 37 + k * 11) % 256 for k in range(n)]
        items += [n, *vs]
        for v in vs:
            want.append((v & 15) - (v & 8) * 2 & 255)
            calls += [f"add {v}", f"low {v}"]
    p, _ = generate(OBJECT_LOOP, caps=caps, bind=board(tmp_path))
    assert ("eng_run0" in p.text()) == is_run
    assert run(tmp_path, items, OBJECT_LOOP, caps=caps, bind=board(tmp_path)) == want
    assert log(tmp_path) == calls


def test_no_run_with_a_task_of_an_object(tmp_path):
    body = """
    logic [7:0] n; bit [31:0] t; i.get(n);
    while (n != 0) begin score.pause(int'(n), t); o.put(8'(t)); n--; end"""
    p, _ = generate(body, caps=(8, 8), bind=board(tmp_path))
    assert p.loops[0].why and "eng_run0" not in p.text()
    assert run(tmp_path, [3, 1], body, caps=(8, 8), bind=board(tmp_path)) == [4, 3, 2, 2]


@pytest.mark.parametrize("call, bind, text", [
    ("score.add(n);", None, "no C is bound to the interface 'board'"),
    ("score.add(n);", dict(c_type="board_t", functions={"low": "f"}), "'score.add': the binding of 'board' has no C function"),
    ("n = 8'(score.low(n));", dict(c_type="board_t", functions={"add": "f"}), "'score.low': the binding"),
    ("begin bit b; b = 0; n[0] = score.both(b); end", dict(c_type="board_t", prefix="b"), "a result and an output"),
])
def test_object_refused_with_position(call, bind, text):
    with pytest.raises(ProcError) as e:
        generate(f"logic [7:0] n;\n i.get(n);\n {call}\n o.put(n);", bind=bind)
    assert text in str(e.value)
    assert str(e.value).startswith("m.sv:8:"), str(e.value)


PLAIN = ", input bit [2:0] who, input desc_t base"
# a wait, and a loop that becomes a run; a local that hides an input
PLAIN_BODY = """
    logic [7:0] v; bit go;
    i.get(v); o.put(v + 8'(who) + base.a);
    go = 1;
    while (go) begin i.get(v); go = v != 0; if (v[0]) o.put(8'(who)); else o.put(v); end
    begin bit [7:0] who; who = 8'd9; o.put(who); end
"""


@pytest.mark.parametrize("caps", [(1, 1), (16, 16)])
def test_plain_inputs(tmp_path, caps):
    kw = dict(caps=caps, plain=PLAIN.replace("desc_t", "tp::desc_t"), pins=", .who(3'd5), .base('0)")
    p, _ = generate(PLAIN_BODY, **kw)
    assert p.inputs == {"eng": {"who": "in_who", "base": "in_base"}}
    assert [x.why is None for x in p.loops] == [caps == (16, 16)]
    got = run(tmp_path, [10, 3, 4, 0, 20, 0], PLAIN_BODY, values=" p.in_who = 5; p.in_base.a = 100;", **kw)
    assert got == [115, 5, 4, 0, 9, 125, 0, 9]
