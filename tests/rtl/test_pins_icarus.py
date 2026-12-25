#!/usr/bin/env python3
"""Shared pins (route --opt pindir=1) on the fabric's RTL with two-way pads, F1.

Routes four configs with the recommended options and pindir=1, then replays the fault simulation's
stimulus on the generated RTL (Icarus). A pad is one wire: the fabric drives it strongly while
T = 1, else not at all, and the tester drives it through a resistor (pull strength). Every pin value
the model expects must come out, on the gates (sim/pins.py) and on the RTL. The run with the
expected values inverted must fail. About 30 s; SKIP without F1 or Icarus.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import ROOT, SKIP, TEST_RUNS  # noqa: E402

N = 4


def bench(st) -> str:
    """The testbench: rows of st's inputs, one compare per sampled pin."""
    at = {n: i for i, n in enumerate(st.in_names)}
    pads = [n.removesuffix("_EXT") for n in at if n.endswith("_EXT")]
    buses: dict = {}
    for n, i in at.items():
        if m := re.fullmatch(r"(\w+)\[(\d+)\]", n):
            buses.setdefault(m[1], {})[int(m[2])] = i
    ports = [f".UserCLK(r[{at['UserCLK']}])"]
    ports += [f".{b}({{{', '.join(f'r[{bits[k]}]' for k in sorted(bits, reverse=True))}}})" for b, bits in buses.items()]
    wires = []
    for k, q in enumerate(pads):
        ports += [f".{q}_O_top(p[{k}])", f".{q}_I_top(i[{k}])", f".{q}_T_top(t[{k}])"]
        wires += [f"  assign (pull1, pull0) p[{k}] = r[{at[q + '_EXT']}];      // the tester",
                  f"  assign (strong1, strong0) p[{k}] = t[{k}] ? i[{k}] : 1'bz;   // the pad"]
    w, n = len(at), len(pads)
    return "\n".join([
        "`timescale 1ps/1ps", "module tb;", f"  reg [{w - 1}:0] rows [0:9999], r;",
        f"  reg [{2 * n - 1}:0] want [0:9999], e;   // {{compared, value}} per pad", "  reg [8*200:1] f;",
        "  integer rn, k, j, cmp, bad;", f"  wire [{n - 1}:0] p, i, t;", *wires, f"  fabtest_top dut({', '.join(ports)});",
        "  initial begin", '    if (!$value$plusargs("rows=%s", f)) $finish;', "    $readmemb(f, rows);",
        '    if (!$value$plusargs("want=%s", f)) $finish;', "    $readmemb(f, want);",
        '    if (!$value$plusargs("n=%d", rn)) $finish;', "    cmp = 0; bad = 0;",
        "    for (k = 0; k < rn; k = k + 1) begin", "      r = rows[k]; #1000; e = want[k];",
        f"      for (j = 0; j < {n}; j = j + 1) if (e[{n} + j]) begin",
        "        cmp = cmp + 1; if (p[j] !== e[j]) bad = bad + 1;", "      end", "    end",
        '    $display("RESULT %0d compared, %0d wrong", cmp, bad);', "    $finish;", "  end", "endmodule", ""])


def write_mem(d: Path, st) -> int:
    """<config>.rows, .want and .inv (expected values inverted); returns the pin values compared."""
    pads = [n.removesuffix("_EXT") for n in st.in_names if n.endswith("_EXT")]
    pos = [pads.index(n.removesuffix("_PIN")) for n in st.out_names]
    (d / f"{st.name}.rows").write_text("\n".join("".join("x" if v > 1 else str(v) for v in map(int, r[::-1])) for r in st.rows))
    exp, want, inv, n = iter(st.expected), [], [], 0
    for sampled in st.sample:
        row = dict(zip(pos, next(exp))) if sampled else {}
        mask = "".join(str(int(row.get(j, "x") != "x")) for j in range(len(pads)))[::-1]
        val = "".join("1" if row.get(j) == "1" else "0" for j in range(len(pads)))[::-1]
        n += mask.count("1")
        want.append(mask + val)
        inv.append(mask + val.translate(str.maketrans("01", "10")))
    (d / f"{st.name}.want").write_text("\n".join(want))
    (d / f"{st.name}.inv").write_text("\n".join(inv))
    return n


def main() -> None:
    import tomllib
    works = sorted(p for p in (ROOT / "build" / "fabtest").glob("F1-*") if (p / "synth" / "netlist.json").exists())
    if not works or not shutil.which("iverilog"):
        print(f"test_pins_icarus: SKIP ({'no Icarus' if works else 'no F1 work dir'})")
        sys.exit(SKIP)
    from fabtest import export, pipeline, spec
    from fabtest.sim import pins, stimuli
    from fabtest.sim.fastsim import fastsim
    d = TEST_RUNS / "pins_rtl"
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    sp = spec.load(works[0])
    opts = tomllib.loads((ROOT / "src/fabtest/suites/recommended.toml").read_text())["opts"]
    pipeline.route(sp, d, N, 2, False, sr_pulse=True, mem_init=True, opts={**opts, "pindir": 1})
    data = json.loads((d / "configs.json").read_text())
    ff = pipeline.model(sp)
    stims = [stimuli.build_stim(ff, data, c) for c in range(N)]
    bad = []
    gates = fastsim.fault_free(fastsim.Netlist("fabtest", pins.netlist(works[0], data)), stims)
    bad += [f"{n} on the gates: {err}" for n, err in gates.items() if err is not None]
    (d / "tb.v").write_text(bench(stims[0]))
    (d / "timescale.v").write_text("`timescale 1ps/1ps\n")
    files = ["timescale.v", *export.rtl_files(sp, d), str(ROOT / "tb" / "sram_sim.v"),
             str(works[0] / "synth" / "fabtest_top.v"), "tb.v"]
    subprocess.run(["iverilog", "-g2012", "-s", "tb", "-o", "tb.vvp", *files], cwd=d, check=True, capture_output=True)

    def run(st, want: str) -> tuple[int, int]:
        r = subprocess.run(["vvp", "-n", "tb.vvp", f"+rows={st.name}.rows", f"+want={st.name}.{want}", f"+n={len(st.rows)}"],
                           cwd=d, capture_output=True, text=True, timeout=600)
        m = re.search(r"RESULT (\d+) compared, (\d+) wrong", r.stdout)
        return (int(m[1]), int(m[2])) if m else (0, -1)
    n = {st.name: write_mem(d, st) for st in stims}
    with ThreadPoolExecutor(2) as ex:
        for st, (cmp, wrong) in zip(stims, ex.map(lambda s: run(s, "want"), stims)):
            print(f"  {st.name}: {len(st.out_names)} driving pads, {cmp} pin values on the RTL, {wrong} wrong")
            if wrong or not cmp or cmp != n[st.name]:
                bad.append(f"{st.name} on the RTL: {wrong} of {cmp} wrong, {n[st.name]} expected")
    cmp, wrong = run(stims[0], "inv")
    if not cmp or wrong != cmp:
        bad.append(f"inverted values: {wrong} of {cmp} wrong, all must be")
    for b in bad:
        print("  " + b)
    print(f"test_pins_icarus: {'FAIL' if bad else 'pass'} ({N} configs, gates and RTL)")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
