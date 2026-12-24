"""P-form modules in ``cluster_runs``: alone, and beside a G-form arbiter."""
import random
import re
import subprocess

import pytest

pyslang = pytest.importorskip("pyslang")
pytest.importorskip("zuspec.fe.sv")
import test_proc_gform as g
import test_proc_pform as p
from zuspec.be.sw.proc import GformProgram, ProcError
from zuspec.fe.sv.channel_mapper import ChannelMapper
from zuspec.fe.sv.config import SVToZuspecConfig
from zuspec.fe.sv.error import ErrorReporter
from zuspec.fe.sv.module_mapper import ModuleMapper
from zuspec.fe.sv.type_mapper import TypeMapper

#: The interface of the G-form tests, with the tasks of the P-form.
RV_IF = g.RV_IF.replace("  if (PUT_TASK) begin", """\
  task automatic put(input T d); @(posedge clk); load(d); endtask
  task automatic get(output T d); @(posedge clk); d = item; pop(); endtask
  if (PUT_TASK) begin""", 1).replace("import load)", "import load, put)").replace("import pop)", "import pop, get)")

#: a.n beats for each job, in a loop that becomes a run; then the sum.
MAKE = """
module make #(parameter bit ID = 0) (input logic clk, input logic rst, rv_if.cons i, rv_if.prod o);
  import tp::*;
  always begin
    desc_t d; bit [3:0] at; bit [7:0] sum;      // 'at' is a name of the generator too
    i.get(d);
    at = 0; sum = 0;
    while (at < d.n) begin
      o.put('{id: ID, last: 1'b0, v: d.a + 8'(at)});
      sum = sum + (d.a ^ 8'(at));
      at++;
    end
    o.put('{id: ID, last: 1'b1, v: sum});
  end
endmodule
"""
#: One of two inputs per clock, in turns if both have an item.
MERGE = """
(* fw_choice *)
module merge (input logic clk, input logic rst, rv_if.cons a, rv_if.cons b, rv_if.prod o);
  import tp::*;
  bit turn;
  always_ff @(posedge clk)
    if (rst) turn <= 1'b0;
    else begin
      if (a.has && o.room && (!turn || !b.has)) begin : from_a
        o.load(a.item); a.pop(); turn <= 1'b1;
      end
      if (b.has && o.room && (turn || !a.has)) begin : from_b
        o.load(b.item); b.pop(); turn <= 1'b0;
      end
    end
endmodule
"""
SPLIT = """
module split (input logic clk, input logic rst, rv_if.cons i, rv_if.prod x, rv_if.prod y);
  import tp::*;
  always begin
    beat_t t;
    i.get(t);
    if (t.id) y.put(t.v); else x.put(t.v);
  end
endmodule
"""
TOP = """
module top (input bit clk, input bit rst, @PORTS@);
  import tp::*;
  rv_if #(.T(desc_t), .PUT_TASK(0)) i0 (.*);
  rv_if #(.T(desc_t), .PUT_TASK(0)) i1 (.*);
  rv_if #(.T(beat_t)) a (.*);
  rv_if #(.T(beat_t)) b (.*);
  rv_if #(.T(beat_t)) m (.*);
  rv_if #(.T(bit [7:0]), .GET_TASK(0)) o0 (.*);
  rv_if #(.T(bit [7:0]), .GET_TASK(0)) o1 (.*);
@PINS@
  make #(.ID(0)) m0 (.clk, .rst, .i(i0), .o(a));
  make #(.ID(1)) m1 (.clk, .rst, .i(i1), .o(b));
  merge arb (.clk, .rst, .a(a), .b(b), .o(m));
  split s (.clk, .rst, .i(m), .x(o0), .y(o1));
endmodule
"""


def pins(src, ins, outs):
    """``src`` with the channels ``ins`` and ``outs`` at pins of the top."""
    ports = [f"input bit {n}_valid, input bit [11:0] {n}_data, output bit {n}_ready" for n in ins] + \
            [f"output bit {n}_valid, output bit [7:0] {n}_data, input bit {n}_ready" for n in outs]
    lines = [f"  assign {n}.valid = {n}_valid; assign {n}.data = {n}_data; assign {n}_ready = {n}.ready;" for n in ins] + \
            [f"  assign {n}_valid = {n}.valid; assign {n}_data = {n}.data; assign {n}.ready = {n}_ready;" for n in outs]
    return src.replace("@PORTS@", ", ".join(ports)).replace("@PINS@", "\n".join(lines))


MIXED = pins(MAKE + MERGE + SPLIT + TOP, ["i0", "i1"], ["o0", "o1"])


def alone(body, extra=""):
    """The module of the P-form tests with the process ``body``, at the pins."""
    return pins(f"""
module eng (input logic clk, input logic rst, rv_if.cons i, rv_if.prod o);
  import tp::*;
{extra}
  always begin
{body}
  end
endmodule
module top (input bit clk, input bit rst, @PORTS@);
  import tp::*;
  rv_if #(.T(desc_t), .PUT_TASK(0)) i0 (.*);
  rv_if #(.T(logic [7:0]), .GET_TASK(0)) o0 (.*);
@PINS@
  board score (.clk);
  eng u (.clk, .rst, .i(i0), .o(o0));
endmodule
""", ["i0"], ["o0"])


def generate(src, room, bind=None, simulation=False):
    c = pyslang.ast.Compilation()
    head = RV_IF.replace("endpackage", "  typedef struct packed { bit id; bit last; logic [7:0] v; } beat_t;\nendpackage")
    c.addSyntaxTree(pyslang.syntax.SyntaxTree.fromText(head + p.BOARD + src, pyslang.SourceManager(), "m.sv"))
    errors = [d for d in c.getAllDiagnostics() if d.isError()]
    assert not errors, pyslang.DiagnosticEngine.reportAll(c.sourceManager, errors)
    top = next(t for t in c.getRoot().topInstances if t.name == "top")
    types = TypeMapper(SVToZuspecConfig(), ErrorReporter())
    cm = ChannelMapper(types.map_type, simulation=simulation)
    chans = cm.map(top)
    assert chans is not None, [str(e) for e in cm.reporter.errors]
    comps = {}
    for name, m in cm.instances.items():
        mm = ModuleMapper(types.map_type, inputs=True)
        comps[name] = mm.map(m)
        assert comps[name] is not None, [str(e) for e in mm.reporter.errors]
    prog = GformProgram(types.types)
    room = {ch.name: room for ch in chans} if isinstance(room, int) else room
    if bind is not None:
        prog.objects.bind("board", **bind)
    prog.cluster_runs("sys", comps, chans, room)
    return prog, {ch.name: prog.run_channel(ch.item_type, room.get(ch.name, ch.capacity)) for ch in chans}


def run(d, src, inputs, room=1, slow=True, edit=lambda t: t, bind=None, values="", simulation=False):
    """({pin: its items}, busy calls) for ``inputs``, {pin: items as numbers}."""
    prog, ct = generate(src, room, bind, simulation)
    outs = [n for n in ct if re.fullmatch(r"o\d", n)]
    text, take, give = [], [], []
    for n, items in inputs.items():
        c = ct[n].c_name
        text.append(f"static const uint32_t in_{n}[] = {{{', '.join(map(str, items))}}}; static uint32_t at_{n};")
        take.append(f"for (k = 0; at_{n} < {len(items)} && k < {c}_places(&t.c_{n}) && COMES; k++) {{ uint32_t v = "
                    f"in_{n}[at_{n}++]; *{c}_place(&t.c_{n}, k) = {prog.types.unpack(ct[n].item, 'v')}; }}\n"
                    f"{c}_pushed(&t.c_{n}, k);")
    for n in outs:
        c = ct[n].c_name
        give.append(f"for (k = 0; k < {c}_items(&t.c_{n}) && WHEN; k++) printf(\"{n} %u\\n\", (unsigned)*{c}_item(&t.c_{n}, k));\n"
                    f"{c}_popped(&t.c_{n}, k);")
    (d / "m.c").write_text("\n".join([
        "#include <stdio.h>\n#include <stdlib.h>\n#define ZSP_GFORM_CHECK(c, t) do { if (!(c)) { puts(t); exit(1); } } while (0)",
        edit(prog.text()), *text, f"#define WHEN ({int(not slow)} || rand() % 3)",
        # plenty and little input in turns: a module must also wake after a long wait
        "#define COMES (n / 64 % 2 ? WHEN : WHEN && rand() % 8 == 0)" if slow else "#define COMES 1",
        "int main(void) { static sys_t t; uint32_t n, k, calls = 0; sys_init(&t);", p.set_objects(prog), values,
        "for (n = 0; n < 100000; n++) {", *take, *give, "calls += sys_run(&t) != 0; }",
        'fprintf(stderr, "%u", calls); return 0; }']))
    r = subprocess.run(["gcc", "-Wall", "-Werror", "-Wno-unused-function", "-g", "-fsanitize=undefined,address",
                        "-fno-sanitize-recover=all", "m.c", "-o", "m"], cwd=d, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-3000:]
    r = subprocess.run([d / "m"], capture_output=True, text=True, timeout=10)
    got = {n: [] for n in outs}
    for n, v in (x.split() for x in r.stdout.splitlines() if re.fullmatch(r"o\d \d+", x)):
        got[n].append(int(v))
    return got, int(r.stderr) if r.returncode == 0 else r.stderr


def jobs(seed, count=150):
    rng = random.Random(seed)
    return [(rng.randrange(256), rng.randrange(16)) for _ in range(count)]


def made(items):
    out = []
    for a, n in items:
        out += [a + k & 255 for k in range(n)]
        out.append(sum(a ^ k for k in range(n)) & 255)
    return out


INPUTS = {"i0": jobs(1), "i1": jobs(2)}
WANT = {"o0": made(INPUTS["i0"]), "o1": made(INPUTS["i1"])}
PINS = {n: [a << 4 | k for a, k in v] for n, v in INPUTS.items()}


@pytest.mark.parametrize("room", [{}, 1, 3, 5, 64])
def test_beside_an_arbiter(tmp_path, room):
    got, _ = run(tmp_path, MIXED, PINS, room)
    assert got == WANT


def test_calls_are_few(tmp_path):
    calls = {r: run(tmp_path, MIXED, PINS, r, slow=False) for r in (1, 64)}
    assert all(got == WANT for got, _ in calls.values())
    assert calls[64][1] * 10 < calls[1][1]


def test_loops_are_reported():
    prog, _ = generate(MIXED, 64)
    assert [(l.process, l.why) for l in prog.loops if l.process != "sys_s"] == [("sys_m0", None), ("sys_m1", None)]
    assert "sys_m0_run0(l, c_o)" in prog.text()
    prog, _ = generate(MIXED, 1)
    assert "no room for four rounds" in prog.loops[0].why and "sys_m0_run0" not in prog.text()


@pytest.mark.parametrize("room", [1, 5, 9, 64])
def test_alone(tmp_path, room):
    """The loop with a break, a continue and rounds that differ, as on rt-core."""
    rng = random.Random(1)
    items = []
    for _ in range(60):
        n = rng.randrange(14)
        items.append((rng.randrange(256), n))
        items += [(rng.randrange(256), rng.choice([15, 14, 1, 2, 5, 8, 9, 12])) for _ in range(n)]
    while True:
        try:
            want = p.runs_model(items)
            break
        except StopIteration:
            items.pop()
    assert len(want) > 100
    got, _ = run(tmp_path, alone(p.RUNS), {"i0": [a << 4 | n for a, n in items]}, room)
    assert got == {"o0": want}


@pytest.mark.parametrize("room, old, new", [
    (1, r"if \(!\w+_places\(c_o\)\) return 0;", r""),                   # a put that does not wait
    (1, r"if \(!\w+_items\(c_i\)\) return 0;", r""),                    # a get that does not wait
    (1, r"l->at = \d+; (/\* o\.put)", r"\1"),                           # goes on at another place
    (1, r"t->c_a\.news & 2", "0"),                                      # not woken by places
    (1, r"t->c_i0\.news & 1", "0"),                                     # not woken by items
    (64, r"l->sum = v_sum;", ""),                                       # a local that a run does not write back
    (64, r"& m_o\]", "& (m_o >> 1)]"),                                  # the wrong place in the ring
    (64, r"( k = \w+_places\(c_o\));", r"\1 + 1;"),                      # a run beyond the room
])
def test_planted_error_is_seen(tmp_path, room, old, new):
    def edit(t):
        t, n = re.subn(old, new, t)
        assert n
        return t
    assert run(tmp_path, MIXED, PINS, room, edit=edit)[0] != WANT


def test_refused():
    """A channel with both ends at one module: a call could go on for ever."""
    src = alone(p.RUNS).replace("  eng u", "  rv_if #(.T(desc_t)) z (.*);\n  ring r (.clk, .rst, .i(z), .o(z));\n  eng u")
    with pytest.raises(ProcError, match="'ring' has both ends of a channel"):
        generate(src + """
module ring (input logic clk, input logic rst, rv_if.cons i, rv_if.prod o);
  import tp::*;
  always begin desc_t t; i.get(t); o.put(t); end
endmodule""", 1)


@pytest.mark.parametrize("room", [1, 3, 64])
@pytest.mark.parametrize("slow", [True, False])
def test_object(tmp_path, room, slow):
    want, calls = p.object_model(p.OBJECT_ITEMS)
    src = alone(p.OBJECT, p.OBJECT_FUNC)
    got, _ = run(tmp_path, src, {"i0": [a << 4 | n for a, n in p.OBJECT_ITEMS]}, room, slow, bind=p.board(tmp_path))
    assert got == {"o0": want}
    assert p.log(tmp_path) == calls


def test_a_waiting_task_keeps_the_module_awake(tmp_path):
    """No channel changes while a task waits: the caller must know that there
    is something left to do, and the module must run without news."""
    src = alone("    desc_t d; bit [31:0] t; i.get(d); score.pause(int'(d.a), t); o.put(8'(t));")
    n = len(p.OBJECT_ITEMS)
    got, calls = run(tmp_path, src, {"i0": [a << 4 for a, _ in p.OBJECT_ITEMS]}, 64, False, bind=p.board(tmp_path))
    assert got == {"o0": [a + 1 & 255 for a, _ in p.OBJECT_ITEMS]}
    assert 4 * n <= calls <= 5 * n + 2


def test_object_in_a_run(tmp_path):
    body = p.OBJECT_LOOP.replace("[7:0] n, v; i.get(n)", "[7:0] n, v; desc_t d; i.get(d); n = d.a").replace(
        "i.get(v)", "i.get(d); v = d.a")
    vs = [k * 37 % 256 for k in range(40)]
    for room in (1, 64):
        prog, _ = generate(alone(body), room, p.board(tmp_path))
        assert ("sys_u_run0" in prog.text()) == (room == 64)
        got, _ = run(tmp_path, alone(body), {"i0": [v << 4 for v in (40, *vs)]}, room, bind=p.board(tmp_path))
        assert got == {"o0": [(v & 15) - (v & 8) * 2 & 255 for v in vs]}
        assert p.log(tmp_path) == [x for v in vs for x in (f"add {v}", f"low {v}")]


@pytest.mark.parametrize("room", [1, 64])
def test_plain_inputs(tmp_path, room):
    """Two copies of a module that only their input tells apart."""
    body = p.PLAIN_BODY.replace("i.get(v)", "i.get(d); v = {d.a}").replace("logic [7:0] v;", "logic [7:0] v; desc_t d;")
    src = alone(body).replace("rv_if.prod o);", "rv_if.prod o" + p.PLAIN.replace("desc_t", "tp::desc_t") + ");")
    src = src.replace(".o(o0));", ".o(m), .who(3'd5), .base('0));\n"
                      "  tag t (.clk, .rst, .i(m), .o(o0), .who(8'd7));")
    src = src.replace("  eng u (", "  rv_if #(.T(logic [7:0])) m (.*);\n  eng u (")
    src += """
module tag (input logic clk, input logic rst, rv_if.cons i, rv_if.prod o, input bit [7:0] who);
  always begin logic [7:0] v; i.get(v); o.put(v ^ who); end
endmodule
"""
    prog, _ = generate(src, room)
    names = prog.inputs["sys"]
    assert set(names) == {"u.who", "u.base", "t.who"}
    text = f"t.{names['u.who']} = 5; t.{names['u.base']}.a = 100; t.{names['t.who']} = 128;"
    got, _ = run(tmp_path, src, {"i0": [v << 4 for v in (10, 3, 4, 0, 20, 0)]}, room, values=text)
    assert got["o0"] == [v ^ 128 for v in (115, 5, 4, 0, 9, 125, 0, 9)]


@pytest.mark.parametrize("room", [1, 64])
@pytest.mark.parametrize("slow", [True, False])
def test_idle_ends(tmp_path, room, slow):
    """A model takes the place of one maker, does its work inside, and leaves its
    ends of the shared channels unused: the arbiter serves the other maker alone."""
    top = TOP.replace("make #(.ID(1)) m1 (.clk, .rst, .i(i1), .o(b));", "model m1 (.clk, .rst, .i(i1), .req(b), .ans(back), .o(o1));")
    top = top.replace(".y(o1)", ".y(back)").replace("@PINS@", "  rv_if #(.T(bit [7:0])) back (.*);\n@PINS@")
    src = pins(MAKE + MERGE + SPLIT + """
module first (input logic clk, input logic rst, rv_if.cons i, rv_if.prod o);
  import tp::*;
  always begin desc_t d; i.get(d); o.put(d.a); end
endmodule
module model (input logic clk, input logic rst, rv_if.cons i, rv_if.prod req, rv_if.cons ans, rv_if.prod o);
  first f (.clk, .rst, .i(i), .o(o));
endmodule
""" + top, ["i0", "i1"], ["o0", "o1"])
    prog, ct = generate(src, room, simulation=True)
    assert {"b", "back"} <= set(ct)
    assert "awake_m1_f" in prog.text() and not re.search(r"awake_m1\b", prog.text())
    got, _ = run(tmp_path, src, PINS, room, slow, simulation=True)
    assert got == {"o0": WANT["o0"], "o1": [a for a, _ in INPUTS["i1"]]}
