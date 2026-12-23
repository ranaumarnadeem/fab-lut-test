#!/usr/bin/env python3
"""A fault's status may not depend on its batch or on pruning (toy netlists, against the plain
simulator of test_kernel_oracle).

  python3 tests/sim/test_neighbours.py

glitch: on standard cells a faulty lane that oscillates starts sweeps in random order. A latch
  enable c & ~c, with the ~ three buffers later, must not open there, in any lane.
gated: a fault on the D input of a flop that gates another flop's clock is not pruned.
loop: nor one on the input that set an SR loop of gates during the load.
ring: a pruned fault that starts a ring away from the pads (T) is no failed canary.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]
import common  # noqa: E402,F401  (puts src on the path)
import test_kernel_oracle as o  # noqa: E402
from fabtest import pipeline  # noqa: E402
from fabtest.sim.fastsim import fastsim  # noqa: E402

AND, OR, NOT, BUF, LATCH, DFF = "$_AND_", "$_OR_", "$_NOT_", "$_BUF_", "$_DLATCH_P_", o.DFF


def ring(t, en: str) -> None:
    t.net("rg")
    t.cell(AND, "rg", en, t.cell(NOT, "nrg", "rg"))


def built(t, rows, tmp: Path, n_load: int = 0):
    sample = [0] * n_load + [1] * (len(rows) - n_load)
    nl = fastsim.Netlist("toy", t.write(tmp / "toy.json"))
    gold = o.oracle(t, rows, sample)
    st = fastsim.Stim("toy", t.inputs, np.ascontiguousarray(np.array(rows, dtype=np.uint8)),
                      np.array(sample, dtype=np.uint8), [f"o_{x}" for x in t.outputs],
                      ["".join("x" if v == 2 else str(v) for v in r) for r in gold], n_load=n_load)
    return nl, st, sample, gold


def glitch(bad: list, tmp: Path) -> None:
    for copies in (2, 4, 8):
        t = o.Toy()
        clk, s, x, d, w, m = (t.inp(i) for i in ("clk", "s", "x", "d", "w", "m"))
        ring(t, t.cell(AND, "en", x, s))
        for k in range(copies):
            c = p = t.cell(AND, f"z{k}", s, m)
            for j in range(3):
                p = t.cell(BUF, f"b{k}_{j}", p)
            e = t.cell(OR, f"e{k}", t.cell(AND, f"h{k}", c, t.cell(NOT, f"i{k}", p)), w)
            t.outputs.append(t.cell(LATCH, f"l{k}", e, d))
        t.cell(DFF, "ff", clk, "1", d)
        rows = [(0, 0, 0, 0, 1, 0), (0,) * 6, (0, 0, 0, 1, 0, 0), (0, 1, 0, 1, 0, 0), (0, 0, 0, 1, 0, 0),
                (0, 1, 0, 1, 0, 0), (1, 1, 0, 1, 0, 0)]
        for high in (0, 1):   # m = 1: the enables of the fault-free lane are the ones at risk
            rows = [(*r[:5], high) for r in rows]
            nl, st, sample, gold = built(t, rows, tmp)
            nl.mapped = True
            faults = [("x", 1), ("m", 1), *((f"l{k}", v) for k in range(copies) for v in (0, 1))]
            try:
                got = fastsim.Engine(nl, [st], 1, 200).run_one([(nl.net_bit[n], v) for n, v in faults], 0)
            except RuntimeError as err:
                bad.append(f"glitch, {copies} latches, m = {high}: {err}")
                continue
            for f, g in list(zip(faults, got))[1:]:
                want = o.status(gold, o.oracle(t, rows, sample, f))
                if (g == "D") != (want == "D"):
                    bad.append(f"glitch, {copies} latches, m = {high}: {f} is {g} next to an oscillating fault, {want} alone")


def pruned(bad: list, tmp: Path) -> None:
    cases = {}
    t = o.Toy()
    clk, d, a = t.inp("clk"), t.inp("d"), t.inp("a")
    t.cell(DFF, "q2", t.cell(AND, "cg", t.cell(NOT, "nclk", clk), t.cell(DFF, "q1", clk, "1", d)), "1", a)
    t.outputs = ["q2"]
    cases["gated"] = t, [(0, 0, 0)] * 3 + [(c, x, y) for x, y in ((0, 0), (1, 1), (0, 1), (1, 0), (0, 1), (0, 0))
                                           for c in (0, 1, 0)], 3, ("d", 1)
    t = o.Toy()
    clk, s, r = t.inp("clk"), t.inp("s"), t.inp("r")
    t.net("q")
    t.cell(OR, "q", s, t.cell(AND, "h", "q", t.cell(NOT, "nr", r)))
    t.cell(DFF, "ff", clk, "1", clk)
    t.outputs = ["q"]
    cases["loop"] = t, [(0, 0, 1), (0, 0, 0), (0, 1, 0), (0, 0, 0)] + [(k % 2, 0, 0) for k in range(4)], 4, ("s", 0)
    t = o.Toy()
    clk, x, y = t.inp("clk"), t.inp("x"), t.inp("y")
    ring(t, t.cell(AND, "en", x, y))
    t.cell(DFF, "ff", clk, "1", clk)
    t.outputs = [t.cell(BUF, "oo", clk)]
    cases["ring"] = t, [(0, 0, 0)] * 3 + [(0, 1, 0), (1, 1, 0), (0, 0, 1), (1, 0, 1), (0, 1, 0)], 3, ("clk", 1)
    os.environ["FABTEST_PRUNE_CANARY"] = "1000"   # every pruned pair is simulated too
    for name, (t, rows, n_load, must) in cases.items():
        nl, st, _s, _g = built(t, rows, tmp, n_load)
        fl = [{"net": n, "polarity": v} for n in t.bits if n in nl.net_bit for v in (0, 1)]
        seen = {}
        for prune in ("0", "1"):
            os.environ["FABTEST_PRUNE"] = prune
            try:
                _left, stat = pipeline._drop_group_pruned(nl, None, [st], fl, 1, 2)
            except SystemExit as err:
                bad.append(f"{name}: {err}")
                break
            seen[prune] = {(f["net"], f["polarity"]) for f, z in zip(fl, stat) if z["toy"] == "D"}
        if len(seen) == 2 and (seen["0"] != seen["1"] or must not in seen["0"]):
            bad.append(f"{name}: detected without pruning {sorted(seen['0'])}, with it {sorted(seen['1'])}")
    os.environ.pop("FABTEST_PRUNE"), os.environ.pop("FABTEST_PRUNE_CANARY")


def main() -> int:
    os.environ["FASTSIM_NETLIST_CACHE"] = "0"
    bad: list = []
    with tempfile.TemporaryDirectory() as tmp:
        glitch(bad, Path(tmp))
        pruned(bad, Path(tmp))
    for b in bad:
        print("test_neighbours:", b)
    print(f"test_neighbours: {'FAIL' if bad else 'pass'}")
    return bool(bad)


if __name__ == "__main__":
    sys.exit(main())
