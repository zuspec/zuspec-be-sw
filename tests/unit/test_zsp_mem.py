"""The runtime's memory with claims (``zsp_mem.h``) alone: what is a conflict, the text of the report, and that it ends the program.
Random calls against the hardware description of the same rules are in fw-axi-dma, ``checks/mem/cmem.py``."""
import subprocess
from pathlib import Path

import pytest

import zuspec.be.sw

INCLUDE = Path(zuspec.be.sw.__file__).parent / "share/include"

HEAD = """
#include "zsp_mem.h"
static uint8_t b[256];
static zsp_mem_t m;
static void line(void *arg, const char *text) { (void)arg; puts(text); }
static inline void saw(const char *call) { printf("%s: %d %llx %x\\n", call, m.r_what, (unsigned long long)m.r_with, m.r_at); }
int main(void) {
    zsp_mem_init(&m, b, sizeof(b));
    m.on_report = line;
    for (int i = 0; i < 256; i++) b[i] = (uint8_t)i;
    zsp_mem_set_name(&m, 2, "the processor");
"""


def run(tmp_path, body):
    (tmp_path / "t.c").write_text(HEAD + body + "    return 0;\n}\n")
    subprocess.run(["gcc", "-O1", "-Wall", "-Wextra", "-Werror", "-fsanitize=undefined,address", "-fno-sanitize-recover=all", "-I", str(INCLUDE),
                    "-o", "t", "t.c"], cwd=tmp_path, check=True, timeout=60)
    return subprocess.run(["./t"], cwd=tmp_path, capture_output=True, text=True, timeout=10)


def test_two_copies_and_a_processor(tmp_path):
    r = run(tmp_path, """
    m.stop = 0;
    zsp_mem_claim(&m, 0, 0x83, 5, ZSP_MEM_EXCLUSIVE); zsp_mem_claim(&m, 0, 0x10, 5, ZSP_MEM_SHARE);
    zsp_mem_claim(&m, 1, 0x88, 8, ZSP_MEM_EXCLUSIVE); zsp_mem_claim(&m, 1, 0x12, 8, ZSP_MEM_SHARE);
    zsp_mem_write(&m, 2, 0x80, 0, 0x7, 8);     saw("beside");
    zsp_mem_read(&m, 2, 0x10, 8);              saw("read of a source");
    zsp_mem_write(&m, 2, 0x10, ~0ull, 0x14, 8); saw("write of a source");
    zsp_mem_read(&m, 2, 0x80, 8);              saw("read of a destination");
    zsp_mem_claim(&m, 1, 0x8f, 1, ZSP_MEM_SHARE); saw("own order");
    zsp_mem_copy(&m, 0, 0x83, 0x10, 6);        saw("too long");
    zsp_mem_copy(&m, 0, 0x83, 0x10, 5);        saw("copy");
    zsp_mem_release(&m, 0, 0x83, 5);           saw("release");
    zsp_mem_release(&m, 0, 0x83, 5);           saw("again");
    printf("%llx\\n", (unsigned long long)zsp_mem_read(&m, 2, 0x80, 8));
    zsp_mem_read(&m, 2, 0xfc, 8);              saw("outside");
    printf("%u held\\n", m.n_held);
""")
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == """\
beside: 0 0 0
read of a source: 0 0 0
CONFLICT: the processor writes 00000012..00000012, but party 0 holds 00000010..00000014 shared
CONFLICT: the processor writes 00000012..00000012, but party 1 holds 00000012..00000019 shared
CONFLICT: the processor writes 00000014..00000014, but party 0 holds 00000010..00000014 shared
CONFLICT: the processor writes 00000014..00000014, but party 1 holds 00000012..00000019 shared
write of a source: 3 3 12
CONFLICT: the processor reads 00000080..00000087, but party 0 holds 00000083..00000087 exclusive
read of a destination: 2 1 83
CONFLICT: party 1 claims 0000008f..0000008f shared, but party 1 holds 00000088..0000008f exclusive
own order: 1 2 8f
CONFLICT: party 0 copies from 00000010..00000015, but has not claimed byte 00000015
CONFLICT: party 0 copies to 00000083..00000088, but has not claimed byte 00000088 exclusive
too long: 4 0 15
copy: 0 0 0
release: 0 0 0
CONFLICT: party 0 releases 00000083..00000087, which it has not claimed
again: 5 0 83
ff13ff1110000000
CONFLICT: the processor uses 000000fc..00000103, which is not all in the memory
outside: 6 0 fc
4 held""".splitlines()


@pytest.mark.parametrize("bad, text", [
    ("zsp_mem_write(&m, 2, 0x20, 0, 1, 4);", "CONFLICT: the processor writes 00000020..00000020, but"),
    ("for (int i = 0; i < 64; i++) zsp_mem_claim(&m, 1, 0x40 + i, 1, ZSP_MEM_SHARE);", "more claims at once than 64"),
    ("for (int i = 0; i < 33; i++) zsp_mem_enter(&m, \"x\");", "more parties than 32"),
])
def test_ends_the_program(tmp_path, bad, text):
    r = run(tmp_path, f"""
    zsp_mem_claim(&m, 0, 0x20, 4, ZSP_MEM_SHARE);
    puts("fine"); {bad} puts("went on");
""")
    assert r.returncode == 1 and text in r.stdout + r.stderr
    assert "fine" in r.stdout and "went on" not in r.stdout
