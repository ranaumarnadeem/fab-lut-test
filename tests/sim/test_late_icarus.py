#!/usr/bin/env python3
"""The transition fault model against real delays in Icarus.

The model (fsim.c, edge): in an at-speed window the faulty net does not show its change since the
last clock edge; at the next edge the change has arrived. Here the same random netlists run in
Verilog with a delay on that one net, longer than a clock period and arriving before the edge
after the next (rise only, or fall only), and no other delay. At the end of every period
both must give the same outputs. The inputs are held in the at-speed windows, as in a burst: when
they change there too, a net can fall at the edge and rise again in the same window, and the model,
which compares settled values, does not see that second rise come late.
The model is test_kernel_oracle's plain simulator, which that test compares with the kernel.
"""
from __future__ import annotations

import random
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_kernel_oracle as ko  # noqa: E402

T, LATE, SLOW = 100, 120, 1000   # clock period, the net's delay (T .. 1.5 T: inputs change at T / 2), a slow period
OPS = {"$_AND_": "{0} & {1}", "$_OR_": "{0} | {1}", "$_NOT_": "~{0}", "$_BUF_": "{0}"}


def toy(rng: random.Random) -> ko.Toy:
    """Flops on one clock and gates: no latch or gated clock, which a late arrival inside a
    period could trigger. Input r = 0 clears every flop, so nothing stays X (Verilog passes a
    change to X on without the delay)."""
    t = ko.Toy()
    clk, r = t.inp("clk"), t.inp("r")
    nr = t.cell("$_NOT_", "nr", r)
    data = [t.inp(f"d{k}") for k in range(rng.randint(2, 3))]
    flops = [t.net(f"q{k}") for k in range(rng.randint(3, 7))]
    pool = data + flops
    for k in range(rng.randint(8, 25)):
        typ = rng.choice(list(OPS))
        pool.append(t.cell(typ, f"g{k}", *rng.sample(pool, 2 if typ in ("$_AND_", "$_OR_") else 1)))
    for f in flops:
        en = rng.choice(["1", "1", t.cell("$_OR_", f"e_{f}", nr, rng.choice(pool))])
        t.cell(ko.DFF, f, clk, en, t.cell("$_AND_", f"r_{f}", r, rng.choice(pool)))
    t.outputs = sorted(set(rng.sample(pool, min(len(pool), 5))) | set(flops[:3]))
    return t


def verilog(t: ko.Toy, name: str, fault: tuple | None) -> str:
    """t as a module; the driver of the fault net gives raw_<net>."""
    drv = lambda n: f"raw_{n}" if fault and n == fault[0] else n   # noqa: E731
    lit = lambda n: f"1'b{n}" if n in "01" else n   # noqa: E731
    L = [f"module {name}({', '.join('input i_' + i for i in t.inputs)}, output [{len(t.outputs) - 1}:0] o);"]
    L += [f"{'wire' if n not in t.cells or t.cells[n][0] != ko.DFF or drv(n) != n else 'reg'} {n};" for n in t.bits]
    if fault:
        n, pol = fault
        L.append(f"{'reg' if n in t.cells and t.cells[n][0] == ko.DFF else 'wire'} raw_{n};")
        L.append(f"wire pre; assign #1 pre = raw_{n};")   # no zero-width pulse (two inputs of a gate at once)
        L.append(f"assign #({'0, `LATE' if pol else '`LATE, 0'}) {n} = pre;")
    L += [f"assign {drv(i)} = i_{i};" for i in t.inputs]
    for n, (typ, ins) in t.cells.items():
        a = [lit(i) for i in ins]
        if typ == ko.DFF:
            L.append(f"always @(posedge {a[0]}) if ({a[1]} === 1'b1) {drv(n)} <= {a[2]}; "
                     f"else if ({a[1]} !== 1'b0 && {drv(n)} !== {a[2]}) {drv(n)} <= 1'bx;")
        else:
            L.append(f"assign {drv(n)} = {OPS[typ].format(*a)};")
    L += [f"assign o[{k}] = {o};" for k, o in enumerate(t.outputs)]
    return "\n".join([*L, "endmodule"])


def main() -> None:
    if not shutil.which("iverilog"):
        print("test_late_icarus: SKIP (no iverilog)")
        return
    rng = random.Random(5)
    d = ko.TMP / "late"
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    V, want = [f"`timescale 1ns/1ns\n`define LATE {LATE}"], {}
    top = ["module top;"]
    for k in range(30):
        t = toy(rng)
        rows, edge, when, now, slow = [], [], [], 0, True
        for s in range(18):   # inputs change half a fast period after an edge; a slow window waits after that
            if slow:   # held in an at-speed window, as in a burst
                v = [int(s > 1), *(rng.randint(0, 1) for _ in t.inputs[2:])]
            rows += [(0, *v), (1, *v)]
            when += [now, now + (SLOW if slow else T // 2)]
            slow = s < 2 or rng.random() < 0.5   # the window that this edge starts
            edge += [0, 1 if slow else 2]
            now = when[-1] + T // 2
        sample = [0, 0] * 2 + [1, 0] * 16   # the inputs' step is the end of the period: sampled just before the edge
        nets = [n for n in t.bits if n != "clk"]
        faults = [None] + [(n, p) for n in nets for p in (0, 1)]
        ni = len(t.inputs)
        top.append(f"reg [{ni - 1}:0] i{k} = 0;")
        for j, f in enumerate(faults):
            V.append(verilog(t, f"m{k}_{j}", f))
            top.append(f"wire [{len(t.outputs) - 1}:0] o{k}_{j}; m{k}_{j} u{k}_{j}("
                       + ", ".join(f"i{k}[{q}]" for q in range(ni)) + f", o{k}_{j});")
            want[f"{k}_{j}"] = (f, t, [r for r in ko.oracle(t, rows, sample, f, edge)])
        # time 0 of the rows is at 2000: all inputs 0 have settled by then
        top.append("initial begin")
        at = 0
        for r, w, s, nxt in zip(rows, when, sample, [*when[1:], 0]):
            top.append(f"#{2000 + w - at} i{k} = {ni}'b{''.join(str(x) for x in reversed(r))};")
            at = 2000 + w
            if s:
                top.append(f"#{nxt - w - 1} $display(\"S {k} " + " ".join(["%b"] * len(faults)) + "\", "
                           + ", ".join(f"o{k}_{j}" for j in range(len(faults))) + ");")
                at += nxt - w - 1
        top.append("end")
    (d / "t.v").write_text("\n".join(V + top + ["endmodule"]) + "\n")
    subprocess.run(["iverilog", "-g2012", "-s", "top", "-o", str(d / "t.vvp"), str(d / "t.v")], check=True)
    out = subprocess.run(["vvp", str(d / "t.vvp")], check=True, capture_output=True, text=True).stdout
    got: dict[str, list] = {}
    for ln in out.splitlines():
        if ln.startswith("S "):
            _, k, *vals = ln.split()
            for j, x in enumerate(vals):
                got.setdefault(f"{k}_{j}", []).append(x[::-1])
    bad, known, seen = [], 0, 0
    for key, (f, t, w) in want.items():
        g = got[key]
        gold = want[key.split("_")[0] + "_0"][2]
        assert len(g) == len(w)
        seen += f is not None and ko.status(gold, w) == "D"
        for s, (a, b) in enumerate(zip(w, g)):
            for o, x, y in zip(t.outputs, a, b):
                known += 1
                if str(x) != y:
                    if len(bad) < 5000:
                        bad.append(f"netlist {key} fault {f} sample {s} output {o}: model {x}, Icarus {y}")
    print("\n".join(bad[:10]))
    ok = not bad and seen > 100
    print(f"test_late_icarus: {'pass' if ok else 'FAIL'} ({len(want) - 30} faults, {seen} detected, "
          f"{known} output values compared, {len(bad)} differ)")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
