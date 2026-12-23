#!/usr/bin/env python3
"""The fast kernel (fsim.c) against an independent oracle on small netlists.

The oracle is a plain 3-valued simulator written from the semantics the kernel documents,
with no lanes, ranks or event queue:
  - Verilog values on AND / OR / NOT / BUF; a net no cell drives is X;
  - latch: E = 1 passes D, E = 0 holds, E = X keeps Q where Q = D, else X;
  - flop: a definite rising edge (0 -> 1) with E = 1 takes D; a possible edge with E not 0
    (X -> 1, and any time the clock is X: an X clock may toggle unseen) keeps Q where Q = D,
    else X; flops sample before any of them changes and update together (non-blocking);
  - time line: inputs 0, settle; faults (forced), settle; per step: inputs, settle, sample;
  - status per fault: D, a definite difference at a sampled output; P, X where the fault-free
    output is a definite value; else U.
Cases (all by default, or by name):
  gates     X truth tables of AND / OR / NOT / BUF
  storage   latch and flop over the clock and enable transitions with X
  p         P only against a definite fault-free value (REVIEW 1.4)
  order     flop to flop on one clock, and through a clock buffer (REVIEW K1)
  xclock    a clock that stays X while its source toggles (REVIEW K2)
  lanes     63, 64, 127 and 1023 faults per call (lane word boundaries)
  random    random netlists with latches, flops and X sources: every fault, lane by lane
  chain     transition faults on a flop chain under two-pulse bursts
  hold      a flop and a latch that hold their value while their output is late
  late, late_slow   random, with transition faults: all windows at speed; some slow
"""
from __future__ import annotations

import json
import multiprocessing as mp
import os
import random
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import common  # noqa: E402,F401  (src on sys.path)

os.environ["FASTSIM_NETLIST_CACHE"] = "0"
from fabtest.sim.fastsim import fastsim  # noqa: E402

X = 2
PINS = {"$_AND_": "AB", "$_OR_": "AB", "$_NOT_": "A", "$_BUF_": "A", "$_DLATCH_P_": "ED", "$_DFFE_PP_": "CED"}
OUTPIN = {"$_DLATCH_P_": "Q", "$_DFFE_PP_": "Q"}
DFF = "$_DFFE_PP_"
TMP = common.TEST_RUNS / "oracle"


class Toy:
    """A flat generic-gate netlist; every cell is named by its output net (cell c_<net>)."""

    def __init__(self):
        self.bits: dict[str, int] = {}
        self.inputs: list[str] = []
        self.outputs: list[str] = []
        self.cells: dict[str, tuple[str, list[str]]] = {}

    def net(self, name: str) -> str:
        if name not in ("0", "1") and name not in self.bits:
            self.bits[name] = len(self.bits) + 2
        return name

    def inp(self, name: str) -> str:
        self.inputs.append(self.net(name))
        return name

    def cell(self, typ: str, name: str, *ins: str) -> str:
        self.cells[name] = (typ, [self.net(i) for i in ins])
        return self.net(name)

    def write(self, path: Path) -> Path:
        b = lambda n: n if n in ("0", "1") else self.bits[n]  # noqa: E731
        ports = {n: {"direction": "input", "bits": [self.bits[n]]} for n in self.inputs}
        ports.update({f"o_{n}": {"direction": "output", "bits": [self.bits[n]]} for n in self.outputs})
        cells = {}
        for name, (typ, ins) in self.cells.items():
            op = OUTPIN.get(typ, "Y")
            conn = {p: [b(i)] for p, i in zip(PINS[typ], ins)}
            conn[op] = [self.bits[name]]
            dirs = {p: "input" for p in PINS[typ]}
            dirs[op] = "output"
            cells[f"c_{name}"] = {"type": typ, "port_directions": dirs, "connections": conn}
        nn = {n: {"hide_name": 0, "bits": [bit], "attributes": {}} for n, bit in self.bits.items()}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"modules": {"toy": {"attributes": {"top": 1}, "ports": ports,
                                                         "cells": cells, "netnames": nn}}}))
        return path


# ------------------------------------------------------------------ the oracle

def _and(a, b):
    return 0 if 0 in (a, b) else 1 if a == b == 1 else X


def _or(a, b):
    return 1 if 1 in (a, b) else 0 if a == b == 0 else X


def _keep(q, d):
    return q if q == d and q != X else X


class Oscillates(Exception):
    pass


def oracle(t: Toy, rows, sample, fault=None, edge=None) -> list[list[int]]:
    """Sampled output values (0 / 1 / X) per sample; fault (net, value) forced throughout, or with
    edge (per step, as the kernel's) the net's rise (0) / fall (1) one clock late."""
    comb = [(n, typ, ins) for n, (typ, ins) in t.cells.items() if typ != DFF]
    flops = [(n, ins) for n, (typ, ins) in t.cells.items() if typ == DFF]
    v = {n: X for n in t.bits}
    v["0"], v["1"] = 0, 1
    pc = {n: X for n, _ in flops}
    fn, fv = None, None   # the fault is applied after the t = 0 settle, as in the testbenches

    raw = old = X      # transition fault: the driver's value of fn, the same at the last edge
    late, at = False, 0

    def bad(x):
        nonlocal raw
        if edge is None:
            return fv
        raw = x
        return x if not late else _or(x, old) if fv else _and(x, old)

    def held(n):
        return raw if n == fn and edge is not None else v[n]

    def put(n, x):
        v[n] = bad(x) if n == fn else x

    def settle():
        nonlocal old, late, at
        for _ in range(200):
            for _ in range(10 * len(comb) + 10):
                ch = False
                for n, typ, ins in comb:
                    a = [v[i] for i in ins]
                    if typ == "$_AND_":
                        x = _and(*a)
                    elif typ == "$_OR_":
                        x = _or(*a)
                    elif typ == "$_NOT_":
                        x = X if a[0] == X else 1 - a[0]
                    elif typ == "$_BUF_":
                        x = a[0]
                    else:   # latch: E, D
                        e, d = a
                        x = d if e == 1 else held(n) if e == 0 else _keep(held(n), d)
                    if n == fn:
                        x = bad(x)
                    if x != v[n]:
                        v[n], ch = x, True
                if not ch:
                    break
            else:
                raise Oscillates()
            new = {}
            for n, (c, e, d) in flops:
                c, e, d, q, p = v[c], v[e], v[d], held(n), pc[n]
                pc[n] = c
                defpos = p == 0 and c == 1
                poss = (p == X and c == 1) or c == X
                if defpos and e == 1:
                    new[n] = d
                elif (defpos and e == X) or (poss and e != 0):
                    new[n] = _keep(q, d)
                else:
                    new[n] = q
            before = dict(v)
            if at:   # every flop has sampled: what was late arrives
                old, late, at = raw, at == 2, 0
                if fn is not None:
                    v[fn] = bad(raw)
            for n, x in new.items():
                put(n, x)
            if v == before:
                return
        raise Oscillates()
    for i in t.inputs:
        put(i, 0)
    settle()
    if fault:
        fn, fv = fault
        put(fn, v[fn])
        settle()
    out = []
    for k, (row, s) in enumerate(zip(rows, sample)):
        for i, x in zip(t.inputs, row):
            put(i, int(x))
        at = edge[k] if edge is not None else 0
        settle()
        if s:
            out.append([v[o] for o in t.outputs])
    return out


def status(gold, got) -> str:
    d = p = False
    for g, f in zip(gold, got):
        for a, b in zip(g, f):
            if a != X and b != X and a != b:
                d = True
            elif a != X and b == X:
                p = True
    return "D" if d else "P" if p else "U"


# ------------------------------------------------------------------ compare

def compare(name: str, t: Toy, rows, sample, W: int = 1, faults=None, quiet=False, edge=None) -> list[str]:
    """Kernel vs oracle on t: fault-free outputs and every fault's status; the mismatches."""
    rows = np.ascontiguousarray(np.array(rows, dtype=np.uint8))
    sample = np.array(sample, dtype=np.uint8)
    nl = fastsim.Netlist(name, t.write(TMP / f"{name}.json"))
    st = fastsim.Stim(name, t.inputs, rows, sample, [f"o_{o}" for o in t.outputs], None,
                      None if edge is None else np.array(edge, dtype=np.uint8))
    eng = fastsim.Engine(nl, [st], W=W, limit_factor=200)
    gold = oracle(t, rows, sample)
    if faults is None:
        faults = [(n, v) for n in t.bits for v in (0, 1)]
    faults = [(n, v) for n, v in faults if n in nl.net_bit]   # nets no cell or port touches: none
    bad = []
    per = 64 * W - 1
    for k in range(0, max(1, len(faults)), per):
        part = faults[k:k + per]
        got = eng.run_one([(nl.net_bit[n], v) for n, v in part], 0)
        g, n_out = eng.last_gold
        kg = [[int(x) for x in g[s * n_out:(s + 1) * n_out]] for s in range(len(g) // n_out)] if n_out else []
        if k == 0 and kg != gold:
            bad.append(f"{name}: fault-free outputs: kernel {kg} oracle {gold}")
        for (n, v), s in zip(part, got):
            try:
                o = status(gold, oracle(t, rows, sample, (n, v), edge))
            except Oscillates:
                continue
            if o != s:
                bad.append(f"{name}: {n} {'SA' if edge is None else 'late to '}{v}: kernel {s}, oracle {o}")
    if bad and not quiet:
        print("\n".join(bad[:10]))
    return bad


# ------------------------------------------------------------------ cases

def case_gates() -> list[str]:
    t = Toy()
    a, b = t.inp("a"), t.inp("b")
    x = t.net("x")   # no driver: X
    for typ in ("$_AND_", "$_OR_"):
        for p, q in ((a, b), (a, x), (x, b), (x, x)):
            t.outputs.append(t.cell(typ, f"{typ[2:-1].lower()}_{p}{q}", p, q))
    for p in (a, x):
        t.outputs.append(t.cell("$_NOT_", f"not_{p}", p))
        t.outputs.append(t.cell("$_BUF_", f"buf_{p}", p))
    rows = [(0, 0), (0, 1), (1, 0), (1, 1)]
    return compare("gates", t, rows, [1] * 4)


def case_storage() -> list[str]:
    """Latch and flop with the enable and the clock from definite inputs or through X."""
    t = Toy()
    c, e, d, m = t.inp("c"), t.inp("e"), t.inp("d"), t.inp("m")
    x = t.net("x")
    cx = t.cell("$_OR_", "cx", t.cell("$_AND_", "cm", c, m), t.cell("$_AND_", "xm", x, t.cell("$_NOT_", "nm", m)))
    ex = t.cell("$_OR_", "ex", e, t.cell("$_AND_", "exm", x, t.cell("$_NOT_", "nm2", m)))
    t.outputs += [t.cell("$_DLATCH_P_", "lat", e, d), t.cell("$_DLATCH_P_", "latx", ex, d),
                  t.cell(DFF, "ff", c, "1", d), t.cell(DFF, "ffe", c, e, d),
                  t.cell(DFF, "ffx", cx, "1", d), t.cell(DFF, "ffex", c, ex, d)]
    rng = random.Random(1)
    rows, prev = [], [0, 0, 0, 1]
    for k in range(60):   # one input changes per step: no clock / data race
        r = list(prev)
        r[rng.randrange(4)] ^= 1
        rows.append(tuple(r))
        prev = r
    return compare("storage", t, rows, [1] * len(rows))


def case_p() -> list[str]:
    t = Toy()
    y, z = t.inp("y"), t.inp("z")
    x = t.net("x")
    t.outputs += [t.cell("$_AND_", "py", x, y), t.cell("$_OR_", "pz", x, z)]
    rows = [(1, 0), (1, 0), (0, 1)]
    return compare("p", t, rows, [1] * 3)


def case_order() -> list[str]:
    """q_z -> q_a on one clock (q_a's cell sorts first), and q_s -> q_t with q_t's clock
    through a buffer: each flop must take the other's value from before the edge."""
    t = Toy()
    c, d = t.inp("c"), t.inp("d")
    qz = t.cell(DFF, "q_z", c, "1", d)
    qa = t.cell(DFF, "q_a", c, "1", qz)
    qs = t.cell(DFF, "q_s", c, "1", d)
    qt = t.cell(DFF, "q_t", t.cell("$_BUF_", "cb", c), "1", qs)
    t.outputs += [qz, qa, qs, qt]
    rows = [(0, 1), (1, 1), (0, 1), (0, 0), (1, 0), (0, 0), (1, 0), (0, 1), (1, 1), (0, 1), (1, 1)]
    return compare("order", t, rows, [1] * len(rows))


def case_xclock() -> list[str]:
    """f1 divides the clock but starts X; f2 clocked by f1 must not keep a definite value."""
    t = Toy()
    c, d, r = t.inp("c"), t.inp("d"), t.inp("r")
    x = t.net("x")
    f1 = t.cell(DFF, "f1", c, "1", t.cell("$_NOT_", "nf1", "f1"))
    f2 = t.cell(DFF, "f2", f1, "1", d)
    f3 = t.cell(DFF, "f3", t.cell("$_OR_", "c3", t.cell("$_AND_", "c3a", c, r), t.cell("$_AND_", "c3x", x, t.cell("$_NOT_", "nr", r))), "1", d)
    t.outputs += [f2, f3]
    rows = [(0, 1, 1), (1, 1, 1), (0, 1, 1), (0, 1, 0)] + [(k % 2, 0, 0) for k in range(8)] + \
        [(0, 0, 0), (0, 1, 0), (1, 1, 0)]
    return compare("xclock", t, rows, [1] * len(rows))


def case_lanes() -> list[str]:
    t = Toy()
    ins = [t.inp(f"i{k}") for k in range(4)]
    x = t.net("x")
    for k in range(520):
        t.outputs.append(t.cell("$_AND_" if k % 3 else "$_OR_", f"g{k}", ins[k % 4], x if k % 7 == 0 else ins[(k + 1) % 4]))
    faults = [(n, v) for n in t.bits for v in (0, 1)]
    rows = [(1, 0, 1, 0), (0, 1, 1, 0), (1, 1, 0, 1)]
    bad = []
    for W, n in ((1, 63), (2, 64), (2, 127), (16, 1023)):
        bad += compare(f"lanes_W{W}_{n}", t, rows, [1] * 3, W=W, faults=faults[:n], quiet=True)
    if bad:
        print("\n".join(bad[:10]))
    return bad


def random_toy(rng: random.Random) -> Toy:
    t = Toy()
    clk, en = t.inp("clk"), t.inp("en")
    data = [t.inp(f"d{k}") for k in range(rng.randint(2, 4))]
    xs = [t.net(f"x{k}") for k in range(rng.randint(0, 2))]
    flops = [t.net(f"q{k}") for k in range(rng.randint(1, 6))]
    pool = data + xs + flops + ["0", "1"]
    for k in range(rng.randint(10, 40)):
        r = rng.random()
        if r < 0.15:
            pool.append(t.cell("$_DLATCH_P_", f"l{k}", rng.choice(pool), rng.choice(pool)))
        elif r < 0.3:
            pool.append(t.cell(rng.choice(("$_NOT_", "$_BUF_")), f"g{k}", rng.choice(pool)))
        else:
            pool.append(t.cell(rng.choice(("$_AND_", "$_OR_")), f"g{k}", rng.choice(pool), rng.choice(pool)))
    clocks = [clk, t.cell("$_BUF_", "cb", clk), t.cell("$_AND_", "cg", clk, en)]
    if xs:
        clocks.append(t.cell("$_OR_", "cx", clk, xs[0]))
    for f in flops:
        t.cell(DFF, f, rng.choice(clocks), rng.choice(pool + ["1"] * 4), rng.choice(pool))
    cand = [n for n in pool if n not in ("0", "1")]
    t.outputs = sorted(set(rng.sample(cand, min(len(cand), rng.randint(2, 6)))) | set(flops[:2]))
    return t


def case_chain() -> list[str]:
    """Transition faults on a chain of flops, inputs held for bursts of 2 pulses: a rise is seen
    where the stage changes at the first pulse and missed where it changes at the last one."""
    t = Toy()
    c, d = t.inp("c"), t.inp("d")
    q = d
    for k in range(4):
        q = t.cell(DFF, f"q{k}", c, "1", t.cell("$_BUF_", f"b{k}", q))
    t.outputs.append(q)
    rows, edge, sample = [], [], []
    for v in (0, 0, 0, 1, 0, 1, 1, 0, 0, 0, 0):
        rows.append((0, v)); edge.append(0); sample.append(0)
        for p in (2, 1):
            rows += [(1, v), (0, v)]; edge += [p, 0]; sample += [0, 0]
        sample[-1] = 1
    bad = compare("chain", t, rows, sample, edge=edge)
    gold = oracle(t, rows, sample)
    seen = [status(gold, oracle(t, rows, sample, (f"q{k}", 0), edge)) for k in range(4)]
    if seen != ["D", "U", "D", "U"]:
        bad.append(f"chain: slow-to-rise per stage {seen}")
    return bad


def case_hold() -> list[str]:
    """A flop and a latch that keep their value while their output is late: the change arrives at
    the next edge, the late value is not stored."""
    t = Toy()
    c, d, e = t.inp("c"), t.inp("d"), t.inp("e")
    t.outputs += [t.cell(DFF, "q", c, e, d), t.cell("$_DLATCH_P_", "l", e, d)]
    rows, edge = [], []
    for v, on in ((0, 1), (1, 1), (1, 0), (0, 0), (0, 0), (0, 1), (0, 0), (1, 0), (1, 1), (0, 0), (0, 0)):
        rows += [(0, v, on), (1, v, on), (0, v, on), (0, v, 0)]
        rows += [(0, 1 - v, on), (0, 1 - v, 0), (1, 1 - v, 0), (0, 1 - v, 0)]   # opens and closes in one window
        edge += [0, 2, 0, 0, 0, 0, 2, 0]
    return compare("hold", t, rows, [0, 0, 0, 0, 0, 0, 0, 1] * 11, edge=edge)   # after the change arrived


def case_late(slow: float = 0.0) -> list[str]:
    """Transition faults on random netlists, every clock edge at speed (free) or some slow."""
    return case_random(150, 12 if slow else 11, True, slow)


def case_late_slow() -> list[str]:
    return case_late(0.4)


def case_random(n: int = 150, seed: int = 7, late: bool = False, slow: float = 0.0) -> list[str]:
    rng = random.Random(seed)
    bad = []
    for k in range(n):
        t = random_toy(rng)
        nd = len(t.inputs) - 2
        rows, prev = [], [0] * len(t.inputs)
        for s in range(24):   # clock steps (clk, en) and data steps alternate: no race
            r = list(prev)
            if s % 2:
                r[0] ^= 1
                if rng.random() < 0.2:
                    r[1] ^= 1
            else:
                for j in rng.sample(range(2, 2 + nd), rng.randint(1, nd)):
                    r[j] ^= 1
            rows.append(tuple(r))
            prev = r
        try:
            oracle(t, rows, [1] * len(rows))
        except Oscillates:
            continue
        edge = None
        if late:   # rows[s][0] is the clock: it rises at the first step of each pair
            edge = [0 if not r[0] or (s and rows[s - 1][0]) else 1 if rng.random() < slow else 2
                    for s, r in enumerate(rows)]
        bad += compare(f"random{seed}_{k}", t, rows, [1] * len(rows), quiet=True, edge=edge)
    if bad:
        print(f"{len(bad)} mismatches; first ones:\n" + "\n".join(bad[:12]))
    return bad


CASES = {"gates": case_gates, "storage": case_storage, "p": case_p, "order": case_order,
         "xclock": case_xclock, "lanes": case_lanes, "random": case_random,
         "chain": case_chain, "hold": case_hold, "late": case_late,
         "late_slow": case_late_slow}


def main() -> None:
    names = [a for a in sys.argv[1:] if not a.startswith("-")] or list(CASES)
    fails = []
    fastsim.build_lib()   # once, before the workers
    with mp.get_context("fork").Pool(min(4, len(names))) as pool:
        res = [(n, pool.apply_async(CASES[n])) for n in reversed(names)]   # the long ones first
        res = {n: r.get() for n, r in res}
    for n in names:
        bad = res[n]
        print(f"{'ok  ' if not bad else 'FAIL'} {n}" + (f": {len(bad)} mismatches" if bad else ""), flush=True)
        if bad:
            fails.append(n)
    print(f"kernel oracle: {len(names) - len(fails)} of {len(names)} cases agree"
          + (f" (failing: {', '.join(fails)})" if fails else ""))
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
