#!/usr/bin/env python3
"""Late clocks (fabtest.sim.lateclock) against real delays in Icarus.

Random netlists with a small clock tree, a burst program, one slow clock buffer at a time. In
Verilog the buffer gets a delay and, where the effect needs it, the flops a clock-to-output delay;
the clock period of a burst is T, high for half of it:
  hold     the buffer 0.3 T late, the data at once
  setup    the buffer 0.3 T late, the data 0.8 T after the clock
  both     the buffer 0.8 T late, the data 0.3 T after the clock
  no-rise  only the rise slow, by 0.6 T: the pulse is over before the buffer has followed
  no-fall  only the fall slow, by 0.6 T: the next clock comes before the buffer has followed
At every sample both must say the same: the outputs differ from the fault-free ones or not.
"""
from __future__ import annotations

import random
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_kernel_oracle as ko  # noqa: E402

from fabtest.sim import lateclock  # noqa: E402
from fabtest.sim.fastsim import fastsim  # noqa: E402

T, SLOW, TOYS, VECTORS = 100, 1000, 40, 12
DELAY = {"hold": (30, 30, 0), "setup": (30, 30, 80), "both": (80, 80, 30),   # rise, fall, a flop's output
         "no-rise": (60, 0, 80), "no-fall": (0, 60, 80)}
OPS = {"$_AND_": "{0} & {1}", "$_OR_": "{0} | {1}", "$_NOT_": "~{0}", "$_BUF_": "{0}"}


def toy(rng: random.Random) -> ko.Toy:
    """Flops on the nets of a clock tree and gates between them; input r = 0 clears every flop."""
    t = ko.Toy()
    tree, r = [t.inp("clk")], t.inp("r")
    nr = t.cell("$_NOT_", "nr", r)
    for k in range(rng.randint(2, 5)):
        tree.append(t.cell("$_BUF_", f"c{k}", rng.choice(tree)))
    data = [t.inp(f"d{k}") for k in range(rng.randint(2, 3))]
    flops = [t.net(f"q{k}") for k in range(rng.randint(4, 9))]
    pool = data + flops
    for k in range(rng.randint(8, 25)):
        typ = rng.choice(list(OPS))
        pool.append(t.cell(typ, f"g{k}", *rng.sample(pool, 2 if typ in ("$_AND_", "$_OR_") else 1)))
    for f in flops:
        en = rng.choice(["1", "1", t.cell("$_OR_", f"e_{f}", nr, rng.choice(pool))])
        t.cell(ko.DFF, f, rng.choice(tree), en, t.cell("$_AND_", f"r_{f}", r, rng.choice(pool)))
    t.outputs = sorted(set(rng.sample(pool, min(len(pool), 5))) | set(flops[:3]))
    return t


def verilog(t: ko.Toy, name: str, slow: str | None, effect: str) -> str:
    """t as a module, the clock net slow with the effect's delay."""
    rise, fall, q = DELAY[effect]
    lit = lambda n: f"1'b{n}" if n in "01" else n   # noqa: E731
    L = [f"module {name}({', '.join('input ' + i for i in t.inputs)}, output [{len(t.outputs) - 1}:0] o);"]
    L += [f"{'reg' if t.cells[n][0] == ko.DFF or n == slow and rise == fall else 'wire'} {n};" for n in t.cells]
    for n, (typ, ins) in t.cells.items():
        a = [lit(i) for i in ins]
        if typ == ko.DFF:
            L.append(f"always @(posedge {a[0]}) if ({a[1]}) {n} <= #{q} {a[2]};")
        elif n == slow and rise == fall:   # the whole pulse comes late
            L.append(f"always @({a[0]}) {n} <= #{rise} {a[0]};")
        else:
            L.append(f"assign {f'#({rise}, {fall}) ' if n == slow else ''}{n} = {OPS[typ].format(*a)};")
    L += [f"assign o[{k}] = {o};" for k, o in enumerate(t.outputs)]
    return "\n".join([*L, "endmodule"])


def main() -> None:
    if not shutil.which("iverilog"):
        print("test_lateclock: SKIP (no iverilog)")
        return
    rng = random.Random(3)
    d = ko.TMP / "lateclock"
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    V, top, cases = ["`timescale 1ns/1ns"], ["module top;"], []
    for k in range(TOYS):
        t = toy(rng)
        rows, edge, sample, when, now = [], [], [], [], 0
        for s in range(2 + VECTORS):   # two slow clocks with r = 0, then the bursts
            v = [int(s > 1), *(rng.randint(0, 1) for _ in t.inputs[2:])]
            n = rng.randint(1, 4) if s > 1 else 1
            for i in range(n):
                rows += [(0, *v), (1, *v), (0, *v)]
                edge += [0, 0 if s < 2 else 1 if i == n - 1 else 2, 0]
                sample += [0, 0, int(s > 1 and i == n - 1)]
                up = now if i else now + SLOW
                down = up + (SLOW if s < 2 else T // 2)
                when += [now, up, down]
                now = down + (T // 2 if i < n - 1 else SLOW)
        nets = [c for c in t.cells if c.startswith("c") and c[1:].isdigit()]
        ni = len(t.inputs)
        top.append(f"reg [{ni - 1}:0] i{k} = 0;")
        mods = [(e, f) for e in DELAY for f in [None, *nets]]
        for j, (e, f) in enumerate(mods):
            V.append(verilog(t, f"m{k}_{j}", f, e))
            top.append(f"wire [{len(t.outputs) - 1}:0] o{k}_{j}; m{k}_{j} u{k}_{j}("
                       + ", ".join(f"i{k}[{q}]" for q in range(ni)) + f", o{k}_{j});")
        top.append("initial begin")
        at = 0
        for q, (r, w, s) in enumerate(zip(rows, when, sample)):
            top.append(f"#{SLOW + w - at} i{k} = {ni}'b{''.join(str(x) for x in reversed(r))};")
            at = SLOW + w
            if s:
                wait = SLOW - 1
                top.append(f"#{wait} $display(\"S {k} " + " ".join(["%b"] * len(mods)) + "\", "
                           + ", ".join(f"o{k}_{j}" for j in range(len(mods))) + ");")
                at += wait
        top.append("end")
        cases.append((t, rows, edge, sample, nets, mods))
    (d / "t.v").write_text("\n".join(V + top + ["endmodule"]) + "\n")
    subprocess.run(["iverilog", "-g2012", "-s", "top", "-o", str(d / "t.vvp"), str(d / "t.v")], check=True)
    out = subprocess.run(["vvp", str(d / "t.vvp")], check=True, capture_output=True, text=True).stdout
    got: dict[int, list] = {}
    for ln in out.splitlines():
        if ln.startswith("S "):
            _, k, *vals = ln.split()
            got.setdefault(int(k), []).append([x[::-1] for x in vals])
    bad, seen, n = [], dict.fromkeys(DELAY, 0), 0
    for k, (t, rows, edge, sample, nets, mods) in enumerate(cases):
        nl = fastsim.Netlist(f"lc{k}", t.write(d / f"{k}.json"))
        assert len(got[k]) == sum(sample)
        for s, r in enumerate(np.flatnonzero(sample)):
            for e in DELAY:   # one sample at a time, the fault-free outputs from Icarus
                look = np.zeros(len(rows), dtype=np.uint8)
                look[r] = 1
                of = {f: got[k][s][j] for j, (x, f) in enumerate(mods) if x == e}
                st = fastsim.Stim(f"lc{k}", t.inputs, np.array(rows, dtype=np.uint8), look, [f"o_{o}" for o in t.outputs],
                                  [of[None]], np.array(edge, dtype=np.uint8))
                res = lateclock.grade(nl, [st], "clk", [nl.net_bit[c] for c in nets if c in nl.net_bit], [e], 1)[e]
                for c in nets:
                    model, real = res[nl.net_bit[c]][0], "D" if of[c] != of[None] else "U"
                    n += 1
                    seen[e] += real == "D"
                    if model != real:
                        bad.append(f"netlist {k} {e} at {c}, sample {s}: model {model}, Icarus {real}")
    print("\n".join(bad[:10]))
    ok = not bad and min(seen.values()) >= 40
    print(f"test_lateclock: {'pass' if ok else 'FAIL'} ({n} samples of {TOYS} netlists compared, {len(bad)} differ; "
          "the outputs differ from the fault-free ones in " + ", ".join(f"{v} {e}" for e, v in seen.items()) + ")")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
