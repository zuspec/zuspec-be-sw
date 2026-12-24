"""G-form modules as C: two small modules with a channel between them, read by
zuspec-fe-sv and compared with Verilator in every clock."""
import re
import shutil
import subprocess

import pytest

pyslang = pytest.importorskip("pyslang")
pytest.importorskip("zuspec.fe.sv")
import test_proc_pform as p_form
from zuspec.be.sw.proc import GformProgram, ProcError
from zuspec.fe.sv.channel_mapper import ChannelMapper
from zuspec.fe.sv.config import SVToZuspecConfig
from zuspec.fe.sv.error import ErrorReporter
from zuspec.fe.sv.module_mapper import ModuleMapper
from zuspec.fe.sv.type_mapper import TypeMapper

RV_IF = """
interface rv_if #(type T = logic, int unsigned BUF = 1, bit PUT_TASK = 1, bit GET_TASK = 1)
    (input logic clk, input logic rst);
  localparam int CW = $clog2(BUF) + 1;
  typedef bit [CW-1:0] cnt_t;
  bit valid, ready; T data;
  wire xfer = valid && ready && !rst;
  T pmem [BUF]; T cmem [BUF];
  cnt_t pwr, prd, cwr, crd;
  wire room = cnt_t'(pwr - prd) < BUF;
  wire has = cwr != crd;
  T item;
  assign item = cmem[crd % BUF];
  function automatic void load(input T d); pmem[pwr % BUF] <= d; pwr <= pwr + cnt_t'(1); endfunction
  function automatic void pop(); crd <= crd + cnt_t'(1); endfunction
  if (PUT_TASK) begin
    assign valid = pwr != prd;
    assign data = pmem[prd % BUF];
    always_ff @(posedge clk) if (rst) prd <= pwr; else if (xfer) prd <= prd + cnt_t'(1);
  end
  if (GET_TASK) begin
    assign ready = cnt_t'(cwr - crd) < BUF;
    always_ff @(posedge clk) if (rst) cwr <= crd; else if (xfer) begin
      cmem[cwr % BUF] <= data; cwr <= cwr + cnt_t'(1); end
  end
  modport prod (output valid, data, input ready, room, import load);
  modport cons (input valid, data, output ready, input has, item, import pop);
endinterface
package tp;
  typedef struct packed { logic [7:0] a; logic [3:0] n; } desc_t;
endpackage
"""

DESIGN = """
module first (input logic clk, input logic rst, rv_if.cons i, rv_if.prod m);
  import tp::*;
  bit run; bit [3:0] left; bit [7:0] x, y; desc_t d;
  function automatic bit [7:0] twist(bit [7:0] v); return {v[6:0], v[7]} ^ 8'h1d; endfunction
  always_ff @(posedge clk)
    if (rst) begin run <= 1'b0; left <= 4'd0; end
    else begin
      if (i.has && !run) begin : start
        d <= i.item; left <= i.item.n; run <= 1'b1;
        x <= i.item.a; y <= x;                    // y: x of before
      end
      if (run && left != 0 && m.room) begin : beat
        bit [7:0] t;
        t = x + d.a;
        x <= y; y <= x;                           // a swap
        left <= left - 1;
        d.n <= d.n + 1;
        if (left[0]) x[3:0] <= t[7:4];            // over the swap, in part
        else if (y[1]) y <= twist(t);
        m.load('{a: x ^ t, n: d.n});              // all as before the edge
      end
      if (run && left == 0) begin : finish
        run <= 1'b0; i.pop();
      end
    end
endmodule
module second (input logic clk, input logic rst, rv_if.cons m, rv_if.prod o);
  import tp::*;
  bit [7:0] sum; bit [3:0] cnt; bit [2:0] age; bit full;
  wire [3:0] low = sum[3:0] + cnt;                // no carry
  always_ff @(posedge clk)
    if (rst) begin full <= 1'b0; sum <= 8'd3; age <= 3'd0; end
    else begin
      if (m.has && !full) begin : take
        sum <= sum + m.item.a; cnt <= m.item.n; full <= 1'b1; m.pop();
        for (int k = 0; k < 3; k++) if (age[k]) age[k] <= age[0];
      end
      if (age != 0 && !full) begin : tick        // may fire with take
        age <= age - 1;
      end
      if (full && o.room) begin : give
        o.load({4'd0, low} + sum + 8'(age)); full <= 1'b0; age <= sum[2:0];
      end
    end
endmodule
module top (input bit clk, input bit rst, input bit i_valid, input bit [11:0] i_data, output bit i_ready,
            output bit o_valid, output bit [7:0] o_data, input bit o_ready, output bit [3:0] seen);
  import tp::*;
  rv_if #(.T(desc_t), .BUF(@B@), .PUT_TASK(0)) i (.*);
  rv_if #(.T(desc_t), .BUF(@B@)) m (.*);
  rv_if #(.T(bit [7:0]), .BUF(@B@), .GET_TASK(0)) o (.*);
  assign i.valid = i_valid; assign i.data = i_data; assign i_ready = i.ready;
  assign o_valid = o.valid; assign o_data = o.data; assign o.ready = o_ready;
  assign seen = {i.has, m.has, m.room, o.room};
  first f (.clk, .rst, .i(i), .m(m));
  second s (.clk, .rst, .m(m), .o(o));
endmodule
"""

#: The same with a small memory: read (also outside it), written whole and in part.
ARRAY = DESIGN.replace("@B@", "1").replace("bit [7:0] sum;", "bit [7:0] mem [6]; bit [7:0] sum;").replace(
    "sum <= sum + m.item.a;", "sum <= sum + m.item.a + mem[m.item.n[2:0]];\n"
    "        mem[m.item.n[1:0]] <= m.item.a; mem[4][6:3] <= cnt; mem[cnt[1:0]][0] <= sum[7];")

#: The same stimulus for both: a valid stays up until it is taken.
DRIVE = """
#include <stdio.h>
#include <stdlib.h>
static uint32_t rnd_ = 1;
static uint32_t rnd(void) { rnd_ ^= rnd_ << 13; rnd_ ^= rnd_ >> 17; rnd_ ^= rnd_ << 5; return rnd_ >> 4; }
int main(void) {
    int valid = 0, ready, rst; uint32_t data = 0, n;
    INIT
    for (n = 0; n < 20000; n++) {
        uint32_t busy = n / 500 % 4 + 1;        /* 1: always, 4: seldom */
        if (!valid && rnd() % busy == 0) { valid = 1; data = rnd() & 0xfff; }
        ready = rnd() % (5 - busy) == 0; rst = n < 2 || n % 3000 > 2997;
        if (rst) valid = 0;
        SHOW
        valid = valid && !i_ready;
        EDGE
    }
    return 0; }
"""
PRINT = """printf("%d %d%d%d%d %d %d\\n", i_ready, i_has, m_has, m_room, o_room, o_valid, o_valid ? o_data : 0);"""


def generate(src, room=None, bind=None):
    c = pyslang.ast.Compilation()
    c.addSyntaxTree(pyslang.syntax.SyntaxTree.fromText(RV_IF + p_form.BOARD + src, pyslang.SourceManager(), "m.sv"))
    errors = [d for d in c.getAllDiagnostics() if d.isError()]
    assert not errors, [str(d.code) for d in errors]
    top = next(t for t in c.getRoot().topInstances if t.name == "top")
    types = TypeMapper(SVToZuspecConfig(), ErrorReporter())
    cm = ChannelMapper(types.map_type)
    chans = cm.map(top)
    assert chans is not None, [str(e) for e in cm.reporter.errors]
    comps = {}
    for name, m in cm.instances.items():
        mm = ModuleMapper(types.map_type)
        comps[name] = mm.map(m)
        assert comps[name] is not None, [str(e) for e in mm.reporter.errors]
    p = GformProgram(types.types)
    if bind is not None:
        p.objects.bind("board", **bind)
    p.cluster("pair", comps, chans)
    ct = {ch.name: p.channel(ch) for ch in chans}
    if room is not None:
        p.cluster_runs("runs", comps, chans, room)
    return p, ct


def run_c(d, src, edit=lambda t: t, bind=None):
    p, ct = generate(src, bind=bind)
    i, m, o = (ct[n].c_name for n in "imo")
    text = edit(p.text())
    show = f"""
        int i_ready = {i}_room(&t.c_i), i_has = {i}_has(&t.c_i), m_has = {m}_has(&t.c_m);
        int m_room = {m}_room(&t.c_m), o_room = {o}_room(&t.c_o), o_valid = {o}_has(&t.c_o);
        int o_data = o_valid ? *{o}_item(&t.c_o) : 0; {PRINT}"""
    edge = f"""
        if (rst) {{ pair_reset(&t); more = 1; continue; }}
        if (i_ready && VALID) {{ {i}_load(&t.c_i, {p.types.unpack(ct['i'].item, 'data')}); more = 1; }}
        if (o_valid && ready) {{ {o}_pop(&t.c_o); more = 1; }}
        if (more) more = pair_edge(&t); else slept++;"""
    main = DRIVE.replace("INIT", "static pair_t t; int more = 1, slept = 0; pair_init(&t); " + p_form.set_objects(p)) \
        .replace("SHOW", show + " int offered = valid;").replace("EDGE", edge.replace("VALID", "offered")) \
        .replace("return 0; }", 'fprintf(stderr, "%d", slept); return 0; }')
    (d / "m.c").write_text('#include <stdio.h>\n#include <stdlib.h>\n#define ZSP_GFORM_CHECK(c, t) '
                           "do { if (!(c)) { puts(t); exit(1); } } while (0)\n" + text + main)
    r = subprocess.run(["gcc", "-Wall", "-Werror", "-Wno-unused-function", "-g", "-fsanitize=undefined,address",
                        "-fno-sanitize-recover=all", "m.c", "-o", "m"], cwd=d, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-3000:]
    r = subprocess.run([d / "m"], capture_output=True, text=True, timeout=20)
    return r.stdout.splitlines(), r.stderr


@pytest.fixture(scope="module", params=[1, 2, 4, "array"])
def rtl(request, tmp_path_factory):
    if not shutil.which("verilator"):
        pytest.skip("no verilator")
    d, src = tmp_path_factory.mktemp("g"), ARRAY if request.param == "array" else DESIGN.replace("@B@", str(request.param))
    (d / "m.sv").write_text(RV_IF + src)
    show = """
        t.clk = 0; t.rst = rst; t.i_valid = valid; t.i_data = data; t.o_ready = ready; t.eval();
        int i_ready = t.i_ready, i_has = t.seen >> 3 & 1, m_has = t.seen >> 2 & 1, m_room = t.seen >> 1 & 1;
        int o_room = t.seen & 1, o_valid = t.o_valid, o_data = t.o_data; """ + PRINT
    (d / "main.cpp").write_text('#include "Vtop.h"\n' + DRIVE.replace("INIT", "static Vtop t;")
                                .replace("SHOW", show).replace("EDGE", "t.clk = 1; t.eval();"))
    r = subprocess.run(["verilator", "--cc", "--exe", "--build", "-j", "2", "-Wno-fatal", "-Wno-lint", "-Wno-style",
                        "-CFLAGS", "-O0", "--top-module", "top", "m.sv", "main.cpp"],
                       cwd=d, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-3000:]
    return src, subprocess.run([d / "obj_dir" / "Vtop"], capture_output=True, text=True,
                               check=True).stdout.splitlines()


def first_difference(a, b):
    return next((n for n, (x, y) in enumerate(zip(a, b)) if x != y), None if len(a) == len(b) else -1)


def test_same_as_verilator_in_every_clock(rtl, tmp_path):
    src, want = rtl
    got, slept = run_c(tmp_path, src)
    n = first_difference(want, got)
    assert n is None, (n, want[n], got[n])
    assert len(want) == 20000 and len(set(want)) > 200
    assert int(slept) > 100                     # clocks nobody looked at


@pytest.mark.parametrize("old, new", [
    (r"const (\w+) o_(\w+) = s->\2;", r"const \1 o_\2 = s->\2; (void)o_\2;\n#define o_\2 s->\2"),
    (r"if \(r & 1\) t->awake_s = 1;", ""),      # not woken by an item
    (r"if \(r & 2\) t->awake_f = 1;", ""),      # not woken by room
    # an item reaches the get buffer in the clock it is loaded
    (r"uint32_t move = c->put != c->mv", "uint32_t move = c->put + c->load != c->mv"),
])
def test_planted_error_is_seen(rtl, tmp_path, old, new):
    src, want = rtl

    def edit(t):
        t2, n = re.subn(old, new, t)
        assert n
        return t2
    assert first_difference(want, run_c(tmp_path, src, edit)[0]) is not None


@pytest.mark.parametrize("old, new, text", [
    ("full <= 1'b1; m.pop();", "full = 1'b1; m.pop();", "'full' is a register"),
    ("t = x + d.a;", "t <= x + d.a;", "'t' is a local"),
    ("run <= 1'b0; left <= 4'd0;", "left <= 4'd0; run <= left[0];", "the reset reads what it writes"),
])
def test_refused_with_position(old, new, text):
    src = DESIGN.replace("@B@", "1")
    assert src.count(old) == 1
    src = src.replace(old, new)
    with pytest.raises(ProcError, match=re.escape(text)) as e:
        generate(src)
    assert e.value.loc is not None
    line = (RV_IF + p_form.BOARD + src).splitlines()[e.value.loc.line - 1]
    # The reset has the position of its always_ff.
    assert new in line or "reset" in text and "always_ff" in line


@pytest.mark.parametrize("old, new, text", [
    ("mem[m.item.n[1:0]] <= m.item.a", "mem[m.item.n] <= m.item.a", "can be outside its 6 elements"),
    ("+ sum + 8'(age)", "+ mem[0] + 8'(age)", "is read after an action that writes it"),
])
def test_arrays_refused(old, new, text):
    assert ARRAY.count(old) == 1
    with pytest.raises(ProcError, match=re.escape(text)) as e:
        generate(ARRAY.replace(old, new))
    assert e.value.loc is not None


def test_reset_may_read_before_it_writes():
    generate(DESIGN.replace("@B@", "1").replace("run <= 1'b0; left <= 4'd0;", "run <= 1'b0; left <= left;"))


# ---- many clocks at once

def steady(buf=1, design=DESIGN):
    """The design with results that do not depend on time: ``tick`` fires only
    with ``take``, and its write is the one that counts."""
    src = design.replace("@B@", str(buf))
    old = "if (age != 0 && !full) begin : tick"
    assert src.count(old) == 1
    return src.replace(old, "if (age != 0 && !full && m.has) begin : tick")


RUNS_MAIN = """
static uint32_t in[3000], a[60000], b[60000];
int main(void) {
    static pair_t t; static runs_t u; uint32_t n, i = 0, na = 0, nb = 0, calls = 0; int more;
    for (n = 0; n < 3000; n++) in[n] = rnd() & 0xfff;
    pair_init(&t); pair_reset(&t);
    do {                                        /* clock by clock */
        more = 0;
        if (i < 3000 && I_room(&t.c_i)) { data = in[i++]; I_load(&t.c_i, UNPACK); more = 1; }
        if (O_has(&t.c_o)) { a[na++] = *O_item(&t.c_o); O_pop(&t.c_o); more = 1; }
        more |= pair_edge(&t);
    } while (more || i < 3000);
    runs_init(&u);
    for (i = 0, n = 0; n < 200000; n++) {
        uint32_t busy = SLOW ? n / 50 % 4 + 1 : 1, k;
        for (k = 0; i < 3000 && k < RI_places(&u.c_i) && rnd() % busy == 0; k++) {
            data = in[i++]; *RI_place(&u.c_i, k) = UNPACK; }
        RI_pushed(&u.c_i, k);
        for (k = 0; k < RO_items(&u.c_o) && (!SLOW || rnd() % (5 - busy) == 0); k++) b[nb++] = *RO_item(&u.c_o, k);
        RO_popped(&u.c_o, k);
        calls += runs_run(&u) != 0;
    }
    for (n = 0; n < na && n < nb && a[n] == b[n]; n++) ;
    if (n != na || n != nb) printf("item %u of %u and %u, input %u\\n", n, na, nb, i);
    fprintf(stderr, "%u %u", na, calls);
    return 0; }
"""


def run_runs(d, room, edit=lambda t: t, slow=1, buf=1, design=DESIGN, bind=None):
    """(the difference from ``cluster`` for the same input, items, busy calls)"""
    p, ct = generate(steady(buf, design), room, bind)
    rc = {n: next(c for c in p._run_channels.values() if c.item == ct[n].item
                  and c.capacity == room.get(n, 2 * buf if n == "m" else buf)) for n in "io"}
    main = RUNS_MAIN.replace("UNPACK", p.types.unpack(ct["i"].item, "data")).replace("SLOW", str(slow)).replace(
        "pair_init(&t);", p_form.set_objects(p) + " pair_init(&t);")
    for a, c in ("RI", rc["i"]), ("RO", rc["o"]), ("I", ct["i"]), ("O", ct["o"]):
        main = re.sub(rf"\b{a}_", c.c_name + "_", main)
    rnd = DRIVE[:DRIVE.index("int main")] + "static uint32_t data;\n"
    (d / "m.c").write_text("#include <stdio.h>\n#include <stdlib.h>\n#define ZSP_GFORM_CHECK(c, t) "
                           "do { if (!(c)) { puts(t); exit(1); } } while (0)\n" + edit(p.text()) + rnd + main)
    r = subprocess.run(["gcc", "-Wall", "-Werror", "-Wno-unused-function", "-g", "-fsanitize=undefined,address",
                        "-fno-sanitize-recover=all", "m.c", "-o", "m"], cwd=d, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-3000:]
    r = subprocess.run([d / "m"], capture_output=True, text=True, timeout=30)
    if r.returncode:
        return r.stdout + r.stderr, 0, 0
    return r.stdout, *map(int, r.stderr.split())


@pytest.mark.parametrize("room", [{}, dict(i=1, m=1, o=1), dict(i=3, m=5, o=2), dict(i=64, m=64, o=64)])
def test_runs_give_the_same_items(tmp_path, room):
    diff, items, _ = run_runs(tmp_path, room)
    assert not diff and items > 5000


def test_runs_leave_an_array_in_place(tmp_path):
    """``second`` reads and writes its memory in runs, and no call copies it."""
    room = dict(i=64, m=64, o=64)
    text = generate(steady(design=ARRAY), room)[0].text()
    run = {m: text[text.index(f"static int runs_{m}_run("):].split("\n}\n")[0] for m in "fs"}
    assert "*sp = s0;" in run["f"] and "= *sp" in run["f"]          # no array: as a whole
    assert not re.search(r"= \*sp|\*sp =|s0\.mem|s->mem", run["s"].replace("sp->mem", ""))
    assert run["s"].count("sp->mem[") >= 8                          # read and written, alone and not
    assert "s0.sum = sp->sum;" in run["s"] and "sp->sum = s0.sum;" in run["s"]
    diff, items, _ = run_runs(tmp_path, room, design=ARRAY)
    assert not diff and items > 5000


@pytest.mark.parametrize("old, new", [
    (r"sp->mem\[[^;]*\] = ([^;]*);", r"(void)(\1);"),     # nothing is written
    (r"sp->sum = s0\.sum;", ""),                 # a register is not written back
])
def test_planted_error_with_an_array_is_seen(tmp_path, old, new):
    def edit(t):
        at = t.index("static int runs_s_run(")
        t2, n = re.subn(old, new, t[at:])
        assert n
        return t[:at] + t2
    assert run_runs(tmp_path, dict(i=8, m=8, o=8), edit, design=ARRAY)[0]


def test_a_run_is_long(tmp_path):
    _, _, small = run_runs(tmp_path, dict(i=1, m=1, o=1), slow=0)
    diff, items, large = run_runs(tmp_path, dict(i=64, m=64, o=64), slow=0)
    assert not diff and large * 20 < items < small * 2


@pytest.mark.parametrize("old, new", [
    (r"(/\* take alone \*/\s*while \(.*?\)) && !\(.*\) \{", r"\1) {"),       # tick, which fires with it, is lost
    (r"(/\* give alone \*/\s*while \(left && \()", r"\1 1 || "),                  # its guard is not asked again
    (r"t->c_m\.news & 1", "0"),                 # not woken by items
    (r"t->c_m\.news & 2", "0"),                 # not woken by places
    (r"if \(d_m\) \{ k_m\+\+; \}", "(void)d_m; k_m++;"),
])
def test_planted_error_in_a_run_is_seen(tmp_path, old, new):
    def edit(t):
        at = t.index("typedef struct", t.index("pair_edge("))      # only what cluster_runs adds
        t2, n = re.subn(old, new, t[at:])
        assert n
        return t[:at] + t2
    assert run_runs(tmp_path, dict(i=8, m=8, o=8), edit)[0]


def test_runs_refuse():
    with pytest.raises(ProcError, match="room for 'x'"):
        generate(steady(), dict(x=4))
    with pytest.raises(ProcError, match="a channel for 0 items"):
        generate(steady(), dict(m=0))


# ---- results that depend on time

def edited(src, *edits):
    for old, new in edits:
        assert src.count(old) == 1, old
        src = src.replace(old, new)
    return src


#: ``on`` is 1 only while ``run`` is: ``start`` and ``beat`` exclude each other, but no guard says so.
ON = [("bit run; bit [3:0] left;", "bit run, on; bit [3:0] left;"), ("run <= 1'b0; left <= 4'd0;", "run <= 1'b0; on <= 1'b0; left <= 4'd0;"),
      ("left <= i.item.n; run <= 1'b1;", "left <= i.item.n; run <= 1'b1; on <= 1'b1;"),
      ("if (run && left != 0 && m.room)", "if (on && left != 0 && m.room)"), ("run <= 1'b0; i.pop();", "run <= 1'b0; on <= 1'b0; i.pop();")]
#: ``take`` and ``more`` exclude each other by the item.
KINDS = ("      if (full && o.room) begin : give", "      if (m.has && m.item.n == 4'd5 && !full && o.room) begin : more sum <= 8'd1; m.pop(); end\n"
         "      if (full && o.room) begin : give")


@pytest.mark.parametrize("edits, text, line", [
    ([("age != 0 && !full && m.has", "age != 0 && !full")], "'take' and 'tick' can both be ready", ": tick"),
    ([("age != 0 && !full && m.has", "age != 0 && !full && !m.has")], "action 'tick' asks for 'm.has'", ": tick"),
    ([("if (full && o.room)", "if (full && (o.room || !(m.has && sum[0])))")], "action 'give' asks for 'm.has'", ": give"),
    ([("if (full && o.room)", "if (full && o.room == 1'b1)")], "action 'give' asks for 'o.room'", ": give"),
    ([("cnt <= m.item.n; full <= 1'b1;", "cnt <= m.item.n; full <= 1'b1; if (o.room) sum <= 8'd0;")],
     "action 'take' asks for 'o.room'", "if (o.room)"),
    ([ON[0], *ON[2:]], "'start' and 'beat' can both be ready", ": beat"),            # `on` is not reset
    ([*ON[:4]], "'start' and 'beat' can both be ready", ": beat"),                   # it stays 1
    ([KINDS], "'take' and 'more' can both be ready", ": more"),
])
def test_runs_refuse_what_depends_on_time(edits, text, line):
    src = edited(steady(), *edits)
    with pytest.raises(ProcError, match=re.escape(text)) as e:
        generate(src, {})
    assert "(* fw_choice *)" in str(e.value)
    assert line in (RV_IF + p_form.BOARD + src).splitlines()[e.value.loc.line - 1]
    generate(src)                               # clock by clock there is nothing to refuse
    for m in "first", "second":
        src = src.replace(f"module {m} ", f"(* fw_choice *) module {m} ")
    generate(src, {})


@pytest.mark.parametrize("edits", [
    [], ON, [KINDS, ("if (m.has && !full) begin : take", "if (m.has && m.item.n == 4'd3 && !full) begin : take"),
             ("age != 0 && !full && m.has", "age != 0 && !full && m.has && m.item.n == 4'd3")]])
def test_runs_accept_what_does_not(edits):
    generate(edited(steady(), *edits), {})


@pytest.mark.parametrize("other, ok", [("4'(1 + 2)", True), ("4'(4 + 8)", False), ("4'd4", False)])
def test_runs_know_signed_constants_apart(other, ok):
    """`4'(4 + 8)` of an `int` is -4: not 3 of the same type. Against a constant of another type nothing is claimed."""
    src = edited(steady(), KINDS, ("if (m.has && !full) begin : take", "if (m.has && m.item.n == 4'(4 + 8) && !full) begin : take"),
                 ("m.item.n == 4'd5", f"m.item.n == {other}"),
                 ("age != 0 && !full && m.has", "age != 0 && !full && m.has && m.item.n == 4'(4 + 8)"))
    if ok:
        generate(src, {})
    else:
        with pytest.raises(ProcError, match="can both be ready"):
            generate(src, {})


#: The same with the first module two levels down.
LEVELS = DESIGN.replace("@B@", "1").replace("module top (", """module inner (input bit clk, input bit rst, rv_if.cons i, rv_if.prod m);
  if (1) begin : g first f (.*); end
endmodule
module outer (input bit clk, input bit rst, rv_if.cons i, rv_if.prod m);
  inner u [1] (.clk, .rst, .i(i), .m(m));
endmodule
module top (""").replace("first f (.clk", "outer f (.clk")


def test_a_module_in_levels_gives_the_same(tmp_path):
    p, ct = generate(LEVELS)
    assert set(ct) == set("imo") and "m_f_u_0__g_f;" in p.text()
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    assert run_c(tmp_path / "a", LEVELS) == run_c(tmp_path / "b", DESIGN.replace("@B@", "1"))


def test_two_names_that_are_one_in_c():
    with pytest.raises(ProcError, match="'f.g' and 'f_g' have the same name in C"):
        GformProgram._ends({"f.g": None, "f_g": None}, [])


#: Calls that cancel out: the results are those of DESIGN.
OBJECT = edited(DESIGN, ("  first f (", "  board score (.clk);\n  first f ("),
                ("^ 8'h1d;", "^ 8'h1d ^ 8'(score.low(v)) ^ 8'(signed'(v[3:0]));"),
                ("sum <= sum + m.item.a;", "begin bit signed [3:0] s; s = m.item.a[3:0]; sum <= sum + m.item.a - 8'(score.low(m.item.a)) + 8'(s); end\n"
                 "        score.add(m.item.a);"))


def test_an_object_in_an_action(tmp_path):
    """In every clock as without the object."""
    want = run_c(tmp_path, DESIGN.replace("@B@", "1"))
    assert run_c(tmp_path, OBJECT.replace("@B@", "1"), bind=p_form.board(tmp_path)) == want


@pytest.mark.parametrize("room", [{}, dict(i=64, m=64, o=64)])
def test_an_object_in_runs(tmp_path, room):
    """``runs`` makes the same calls as ``cluster`` before it, once per item."""
    diff, items, _ = run_runs(tmp_path, room, design=OBJECT, bind=p_form.board(tmp_path))
    assert not diff and items > 5000
    adds = [x for x in p_form.log(tmp_path) if x.startswith("add")]
    assert len(adds) == 2 * items and adds[:items] == adds[items:]


@pytest.mark.parametrize("old, new, text", [
    ("if (m.has && !full) begin", "if (m.has && !full && score.now > 3) begin", "a call of an object in the guard"),
    ("if (run && left == 0) begin", "if (run && twist(8'(left)) == twist(8'd0)) begin", "a call of an object in the guard"),
    ("        score.add(m.item.a);", "        begin bit [31:0] at; score.pause(3, at); end", "'score.pause' is a task"),
])
def test_object_refused(tmp_path, old, new, text):
    src = edited(OBJECT.replace("@B@", "1"), (old, new))
    with pytest.raises(ProcError, match=re.escape(text)) as e:
        generate(src, bind=p_form.board(tmp_path))
    assert new.strip() in (RV_IF + p_form.BOARD + src).splitlines()[e.value.loc.line - 1]


def test_object_behind_a_wire_is_refused_in_a_guard(tmp_path):
    src = edited(OBJECT.replace("@B@", "1"), ("sum[3:0] + cnt;", "sum[3:0] + cnt + score.low(sum);"),
                 ("if (full && o.room) begin", "if (full && o.room && low != 4'd3) begin"))
    with pytest.raises(ProcError, match="a call of an object in the guard"):
        generate(src, bind=p_form.board(tmp_path))
