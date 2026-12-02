#!/usr/bin/env python3
"""Stage 0b experiments on the standalone tile testbenches (scripts/tilebench.py).

  tile_exp.py rf|ram|dsp <set> [<set> ...] [--n N] [--jobs J]   experiment sets, saved as npz
  tile_exp.py trace --run d2_hr [--jobs J]                      model values at the block tiles'
                                                                borders, per config and vector
  tile_exp.py rf|ram|dsp A --run d2_hr [--inst all]             replay of the routed configs
  tile_exp.py rf|ram|dsp sat <set>[+<set>]                      SAT check of a set's residue

A mini-config: every BEL-pin mux on input (c mod fan-in), each pin driven from its own border
input through the jump muxes (Plan.pin), the BEL outputs visible at a tile output, the other
muxes on codes that no earlier mini-config has shown at an output (Plan.cover), the rest
random; border inputs without a role get random values every cycle.

Sets (first letter; a trailing "s": shared pads, see the *_SHARE tables):
  RegFile  P ordered address protocol (data all 1 / all 0), B the same with four data patterns,
           W write all 32 words then read all, T today's access pattern (W_en = 1, two address
           bits, the others constant), R random traffic, G B with registered read ports,
           Q the protocol with W_en a constant 1 (a dummy write in the read cycles),
           V write all ascending, read all, write all descending (complement), read all,
           D the protocol on two vector-controlled address bits (rotating), the other three
           constant on all ports (today's pad budget; use Dz: 4 signals),
           C the protocol after an earlier config in the same stimulus wrote the complement
           data through other pin-mux inputs (memory kept across the reconfiguration)
  RAM      P / B ordered address protocol at C = 0, W write the same words then read them,
           F write all 256 words then read all, M the mode mini-configs (C bits, registered
           pass BELs) with random traffic, N the same with the C pins vector-controlled
           (random per cycle), T today's access pattern
  DSP      H fixed harness (Q = C, Q = A, Q = B, product) with 7 signals, I the same with every
           pin its own signal, K / J as H / I with ACCout = 1 (clr), T random values, config 0
After the --n rotation mini-configs every set adds directed ones (at most XMAX) for the
(mux, code) pairs the rotation never showed at an output or a BEL pin.
Results: results/sm0/tiles/<tile>_<set>.npz (fault bits, polarities, status matrix, meta).
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tilebench as tb  # noqa: E402

OUT = Path(os.environ.get("SM_OUT", "results/sm0")) / "tiles"
REP = {"rf": ([(2, 5)], []), "ram": ([(8, 7), (8, 8)], ["Inst_BlockRAM_3"]), "dsp": ([(5, 5), (5, 6)], [])}


def instances(ctx, tag: str) -> list:
    """Every window of a tile type in the fabric: (name, tiles, extra instances)."""
    ff = ctx.ff
    if tag == "rf":
        return [(f"X{t[0] + 1}Y{t[1]}", [t], []) for t in sorted(ff.rf_pins)]
    if tag == "ram":
        inst = [m["inst"] for m in ctx.spec.d["top"]["macros"]]
        return [(f"B{k}", sorted(p["tiles"]), [inst[k]]) for k, p in sorted(ff.bram_pins.items())]
    tops = sorted(t for t, ty in ff.types.items() if ty == "DSP_top")
    return [(f"X{t[0] + 1}Y{t[1]}", [t, (t[0], t[1] + 1)], []) for t in tops]


def window(ctx, tag: str, xin: bool = False, inst: str | None = None) -> tb.Win:
    if inst is None:
        tiles, extra = REP[tag]
        return tb.Win(ctx, tiles, extra, tag, OUT / "win", xin=xin)
    name, tiles, extra = next(x for x in instances(ctx, tag) if x[0] == inst)
    return tb.Win(ctx, tiles, extra, f"{tag}_{name}", OUT / "win", xin=xin)


def populations(win: tb.Win) -> dict:
    """Fault populations of a window (flat bits): sm (switch-matrix nets), sel (select
    latch outputs), leg (border nets a BEL-pin mux reads directly)."""
    ff = win.ctx.ff
    sm = win.sm_faults()
    sel = sorted(set(win.sel_bit.values()))
    leg = set()
    for (t, o), m in win.muxes.items():
        if m.sink == "bel_input":
            for s in m.inputs:
                if s.kind == "tile_input" and ff.canon(t, s.net) in win.border:
                    leg.add(win.border[ff.canon(t, s.net)])
    return {"sm": sm, "sel": sel, "leg": sorted(leg)}


def par(a: int) -> int:
    return bin(a).count("1") & 1


def bits(prefix: str, v: int, n: int) -> dict:
    return {f"{prefix}{i}": (v >> i) & 1 for i in range(n)}


class Need(set):
    """((tile, mux), code) pairs not shown yet; dead: pin inputs the harness could not use."""
    dead: set = set()


def all_pairs(win: tb.Win) -> Need:
    need = Need((i, k) for i, m in win.muxes.items() for k in range(m.fan_in))
    need.dead = set()
    return need


def pin_mux(win: tb.Win, net: str):
    """The mux behind a BEL pin net (through direct wires)."""
    d = win.netdrv.get(net)
    while d is not None and d[0] == "pass":
        d = win.netdrv.get(d[1])
    return (d[1], d[2]) if d is not None and d[0] == "mux" else None


def force_pair(pl: tb.Plan, win: tb.Win, i: tuple, k: int, pinset: set, depth: int = 2) -> bool:
    """Mux i on code k with its output in use: a BEL-pin mux as it is, else visible at a
    window output, else read by one more forced mux (a pin mux, or one that gets visible)."""
    if i in pl.sel:
        return pl.sel[i] == k
    pl.sel[i] = k
    net = pl.ff.canon(i[0], win.muxes[i].net)
    if i in pinset or pl.visible(net):
        return True
    nf, before = len(pl.fail), (dict(pl.sel), dict(pl.sig))
    if pl.observe(net):
        return True
    del pl.fail[nf:]
    pl.sel, pl.sig = dict(before[0]), dict(before[1])
    if depth:
        for r, kr in win.readers_m.get(net, ()):
            if r not in pl.sel and force_pair(pl, win, r, kr, pinset, depth - 1):
                return True
            pl.sel, pl.sig = dict(before[0]), dict(before[1])
    del pl.sel[i]
    return False


def harness(win: tb.Win, pins: list, outs: list, c: int, share: dict | None = None,
            need: set | None = None, force: list | None = None) -> tb.Plan:
    """Mini-config c. pins: (tile, mux, signal): the mux on input c mod fan-in, feeders
    rotated by c // 4; outs: model nets made visible. force: (mux, code) pairs selected
    before anything else (the directed mini-configs for pairs the rotation never showed;
    at most three per mini-config, a pin whose mux is taken keeps no harness signal)."""
    pl = tb.Plan(win)
    pl.prefer = need if need is not None else set()
    pl.forced = []
    pinset = {(t, o) for t, o, _ in pins}
    for i, k in force or ():
        if len(pl.forced) < 3 and force_pair(pl, win, i, k, pinset):
            pl.forced.append((i, k))
    order = pins if (c // 4) % 2 == 0 else pins[::-1]   # who keeps a shared input alternates
    for t, o, sig in sorted(order, key=lambda x: -win.muxes[(x[0], x[1])].fan_in):
        if (t, o) in pl.sel:
            continue
        m = win.muxes[(t, o)]
        sig = (share or {}).get(sig, sig)
        k0 = c % m.fan_in
        if need and c >= 16:   # later mini-configs: the input whose feeder has the most codes left
            def left(k):
                d = win.netdrv.get(win.ctx.ff.canon(t, m.inputs[k].net)) if m.inputs[k].kind != "const" else None
                if ((t, o), k) in need.dead:
                    return 0
                return (((t, o), k) in need) + (sum(1 for i, _ in need if i == (d[1], d[2]))
                                                if d is not None and d[0] == "mux" else 0)
            best = max(range(m.fan_in), key=lambda k: (left(k), -((k - k0) % m.fan_in)))
            if left(best) > 0:
                k0 = best
        nf = len(pl.fail)
        for j in range(m.fan_in):   # the wanted input first; a blocked one falls to the next
            if pl.pin(t, o, (k0 + j) % m.fan_in, sig, rot=c // 4):
                del pl.fail[nf:]
                if j:
                    pl.fail.append(("moved", o, k0, (k0 + j) % m.fan_in))
                    if need is not None:
                        need.dead.add(((t, o), k0))
                break
    for n in outs:
        pl.observe(n, rot=c)
    if need is not None:   # cover the (mux, code) pairs no earlier mini-config has shown
        pl.cover(need, random.Random(3000 + c))
    pl.fill(random.Random(1000 + c))
    if need is not None:
        need -= pl.covered()
        need -= set(pl.forced)
    return pl


XMAX = 24   # directed mini-configs after the rotation, at most


def build(n: int, need: Need, one) -> tuple[list, list]:
    """n rotation mini-configs, then directed ones while a (mux, code) pair is left."""
    stims, meta = [], []
    for c in range(n):
        s, m = one(c, None)
        stims.append(s)
        meta.append(m)
    x = 0
    while need and x < XMAX:   # also the pairs the rotation gave up on (need.dead: constant inputs)
        left = len(need)
        s, m = one(n + x, sorted(need))
        if len(need) == left:
            break
        stims.append(s)
        meta.append(m)
        x += 1
    return stims, meta


def make_stim(win: tb.Win, name: str, plan: tb.Plan, cycles: list[dict], seed: int, bel_bits: dict | None = None,
              before: list | None = None):
    """cycles: signal values per clock; "0" / "1" signals are constants. before: earlier
    phases (plan, cycles, bel_bits) run in the same stimulus, each with its own config
    write and no reset in between (state carried across a reconfiguration)."""
    sb = win.builder()
    rng = random.Random(seed)
    for plan, cycles, bel_bits in list(before or []) + [(plan, cycles, bel_bits)]:
        sb.load({t: win.words(t, plan.sels(t), (bel_bits or {}).get(t, ())) for t in win.tiles})
        sig = plan.signals()
        roles = {b for bs in sig.values() for b in bs}
        freeb = [b for b in win.border.values() if b not in roles]
        for cyc in cycles:
            for s, bs in sig.items():   # "~X": the complement of signal X (a helper inverter)
                v = int(s) if s in ("0", "1") else 1 - cyc.get(s[1:], 0) if s.startswith("~") else cyc.get(s, 0)
                for b in bs:
                    sb.set(b, v)
            for b in freeb:
                sb.set(b, rng.randrange(2))
            sb.cycle()
    return sb.stim(name)


def meta_of(pl: tb.Plan, c: int, cyc: list, need, pins: list, **kw) -> dict:
    return {"c": c, "cycles": len(cyc), "fail": [str(f) for f in pl.fail], "pads": len(pl.signals()),
            "forced": [f"{i[1]}:{k}" for i, k in getattr(pl, "forced", [])],
            "need": len(need) if need is not None else -1,
            "pin": {o: pl.sel.get((t, o)) for t, o, _ in pins}, **kw}


# ---------------------------------------------------------------- RegFile

RF_T = (2, 5)
RF_PINS = [(RF_T, f"D{k}", f"D{k}") for k in range(4)] + [(RF_T, f"W_ADR{k}", f"W{k}") for k in range(5)] + \
          [(RF_T, "W_en", "WE")] + [(RF_T, f"A_ADR{k}", f"A{k}") for k in range(5)] + \
          [(RF_T, f"B_ADR{k}", f"B{k}") for k in range(5)]
RF_SHARE = {**{f"B{i}": f"A{i}" for i in range(5)}, **{f"D{i}": "D0" for i in range(4)}}
# 7 signals: one address bus for the write port and both read ports, one data signal, W_en
RF_SHARE7 = {**{f"{p}{i}": f"W{i}" for p in "AB" for i in range(5)}, **{f"D{i}": "D0" for i in range(4)}}


def rf_cyc(wa: int, d: int, we: int, ra: int, rb: int | None = None) -> dict:
    return {**bits("W", wa, 5), **bits("D", d, 4), "WE": we, **bits("A", ra, 5),
            **bits("B", ra if rb is None else rb, 5)}


def rf_data(a: int, pat: int) -> int:
    return pat if par(a) else pat ^ 15


def rf_protocol(pat: int = 15, n: int = 5, bits=None, base: int = 0) -> list[dict]:
    """W(0), W(2^i), R(0), W(0), R(2^i); data by address parity; every read cycle has
    W_en = 0 with the complement data on the address read (the W_en stuck-at-1 phase).
    bits / base: the protocol on a subset of the address bits, the others held at base."""
    d = lambda a: rf_data(a, pat)   # noqa: E731
    one = [base ^ (1 << i) for i in (range(n) if bits is None else bits)]
    cyc = [rf_cyc(base, d(base), 1, base)]
    cyc += [rf_cyc(a, d(a), 1, base) for a in one]
    cyc += [rf_cyc(base, d(base) ^ 15, 0, base)]
    cyc += [rf_cyc(base, d(base), 1, base)]
    cyc += [rf_cyc(a, d(a) ^ 15, 0, a) for a in one]
    return cyc


def rf_protocol_we1(pat: int = 15, n: int = 5) -> list[dict]:
    """The protocol with W_en a constant 1 (today's pinning): every read cycle writes word 3
    (not a protocol word) with the data of an odd address, so no word is rewritten between
    the second W(0) and its read."""
    d = lambda a: rf_data(a, pat)   # noqa: E731
    cyc = [rf_cyc(0, d(0), 1, 0)]
    cyc += [rf_cyc(1 << i, d(1 << i), 1, 0) for i in range(n)]
    cyc += [rf_cyc(3, d(1), 1, 0)]
    cyc += [rf_cyc(0, d(0), 1, 0)]
    cyc += [rf_cyc(3, d(1), 1, 1 << i) for i in range(n)]
    return cyc


def rf_wara(pat: int = 15, order=None) -> list[dict]:
    """Write all 32 words (ascending), then read all; reads as in rf_protocol."""
    d = lambda a: rf_data(a, pat)   # noqa: E731
    order = list(range(32)) if order is None else order
    return [rf_cyc(a, d(a), 1, 0) for a in order] + [rf_cyc(a, d(a) ^ 15, 0, a) for a in order]


def rf_today(c: int, n: int = 64) -> list[dict]:
    """Today's access as the backbone builds it: W_en = 1, address bits 0 / 1 from two pads
    on the write port and their complement on both read ports, bits 2..4 a constant (the
    config index), data from pads, random vectors."""
    rng = random.Random(100 + c)
    hi = (c % 8) << 2
    out = []
    for _ in range(n):
        p = rng.randrange(4)
        out.append(rf_cyc(hi | p, rng.randrange(16), 1, hi | (p ^ 3)))
    return out


def rf_random(c: int, n: int = 32) -> list[dict]:
    rng = random.Random(200 + c)
    return [rf_cyc(rng.randrange(32), rng.randrange(16), rng.randrange(2), rng.randrange(32), rng.randrange(32))
            for _ in range(n)]


def rf_set(win: tb.Win, kind: str, n: int, share) -> tuple[list, list]:
    ff = win.ctx.ff
    need = all_pairs(win)
    outs = [ff.canon(RF_T, f"{p}D{k}") for p in "AB" for k in range(4)]

    def one(c: int, force):
        shr = dict({"s": RF_SHARE, "z": RF_SHARE7}.get(share) or {})
        if kind == "Q":
            shr["WE"] = "1"
        drv, base = (c % 5, (c + 1) % 5), 0
        if kind == "D":   # two address bits vector-controlled (they rotate), the others constant
            base = (c * 7) % 32 & ~((1 << drv[0]) | (1 << drv[1]))
            shr.update({f"{p}{i}": f"K{(base >> i) & 1}" for p in "WAB" for i in range(5) if i not in drv})
        pl = harness(win, RF_PINS, outs, c, shr, need, force)
        pat = [15, 5, 3, 9][c % 4]
        if share:
            pat = 15
        cyc = {"B": lambda: rf_protocol(pat), "W": lambda: rf_wara(pat), "T": lambda: rf_today(c),
               "V": lambda: rf_wara(pat) + rf_wara(pat ^ 15, list(range(31, -1, -1))),
               "C": lambda: rf_protocol(pat),
               "D": lambda: [dict(x, K0=0, K1=1) for x in rf_protocol(pat, bits=drv, base=base)],
               "R": lambda: rf_random(c), "P": lambda: rf_protocol(15), "Q": lambda: rf_protocol_we1(pat),
               "G": lambda: rf_protocol(pat) + rf_protocol(pat)[-1:] * 2}[kind]()
        bel = {RF_T: (0, 1)} if kind == "G" else None   # AD_reg / BD_reg: registered read data
        before = None
        if kind == "C":   # an earlier config (other pin-mux inputs) wrote the complement data
            p0 = harness(win, RF_PINS, outs, c + 3, shr)
            before = [(p0, rf_protocol(pat ^ 15)[:6], None)]
        stim = make_stim(win, f"{kind}{c:02d}", pl, cyc, 5000 + c, bel, before)
        return stim, meta_of(pl, c, cyc, need, RF_PINS)
    return build(n, need, one)


# ---------------------------------------------------------------- RAM_IO pair + BlockRAM

def ram_pins(win: tb.Win) -> tuple[list, list, dict]:
    """(pins, read data nets, pass BEL config bits per tile: {"out": [...], "in": [...]})."""
    ctx, ff = win.ctx, win.ctx.ff
    bp = next(p for p in ff.bram_pins.values() if sorted(p["tiles"]) == sorted(win.tiles))
    pins = []
    for key, pre in (("wr_addr", "WA"), ("rd_addr", "RA"), ("wr_data", "D"), ("C", "C")):
        for i, n in enumerate(bp[key]):
            t, o = pin_mux(win, n)
            pins.append((t, o, f"{pre}{i}"))
    passb = {t: {"out": [], "in": []} for t in win.tiles}
    for t, w in win.tiles.items():
        off = 0
        for b in ctx.spec.types[w.typ]["bels"]:   # BEL config bits come first, in BEL order
            nb = b["config_bits"]
            if b["module"].startswith("OutPass"):
                passb[t]["out"] += list(range(off, off + nb))
            elif b["module"].startswith("InPass"):
                passb[t]["in"] += list(range(off, off + nb))
            off += nb
    return pins, list(bp["rd_data"]), passb


def ram_cyc(wa: int, d: int, we: int, ra: int, cb: int = 0, c4: int = 0) -> dict:
    """One BlockRAM cycle; wr_data[20] is the write enable unless C4 (always write)."""
    d &= 0xFFFFFFFF
    if not c4:
        d = (d | (1 << 20)) if we else (d & ~(1 << 20))
    return {**bits("WA", wa, 8), **bits("RA", ra, 8), **bits("D", d, 32), **bits("C", cb, 6)}


def ram_data(a: int, pat: int) -> int:
    return pat if par(a) else pat ^ 0xFFFFFFFF


RAM_PAT = [0xFFFFFFFF, 0x55AA33CC, 0x0F0F5A5A, 0x9669C33C]


def ram_protocol(pat: int, n: int = 8) -> list[dict]:
    """W(0), W(2^i), R(0), W(0), R(2^i). The read port never reads the address written in the
    same cycle; a read cycle has WE = 0 with the complement data on the word read next (the
    WE stuck-at-1 phase); two idle cycles at the end (read latency, registered modes)."""
    d = lambda a: ram_data(a, pat)   # noqa: E731
    nxt = lambda i: 1 << ((i + 1) % n)   # noqa: E731
    cyc = [ram_cyc(0, d(0), 1, 1)]
    cyc += [ram_cyc(1 << i, d(1 << i), 1, 0) for i in range(n)]
    cyc += [ram_cyc(1, ~d(1), 0, 0)]
    cyc += [ram_cyc(0, d(0), 1, 1)]
    cyc += [ram_cyc(nxt(i), ~d(nxt(i)), 0, 1 << i) for i in range(n)]
    return cyc + [ram_cyc(3, ~d(3), 0, 0)] * 2


def ram_protocol_z(pat: int, n: int = 8) -> list[dict]:
    """The protocol when the read address is the complement of the write address (one
    address bus and eight inverters): a word a is read with the write address ~a and WE = 0.
    The WE stuck-at-1 phase is its own two cycles at the end (an attempt on word 1, then its
    read)."""
    d = lambda a: ram_data(a, pat)   # noqa: E731
    cyc = [ram_cyc(0, d(0), 1, 255)]
    cyc += [ram_cyc(1 << i, d(1 << i), 1, 255 ^ (1 << i)) for i in range(n)]
    cyc += [ram_cyc(255, ~d(0), 0, 0)]
    cyc += [ram_cyc(0, d(0), 1, 255)]
    cyc += [ram_cyc(255 ^ (1 << i), ~d(1 << i), 0, 1 << i) for i in range(n)]
    cyc += [ram_cyc(1, ~d(1), 0, 254), ram_cyc(254, ~d(1), 0, 1)]
    return cyc + [ram_cyc(254, ~d(1), 0, 1)] * 2


def ram_wara(pat: int, words: list[int]) -> list[dict]:
    """Write the words in order, then read them in order (WE = 0, complement data offered
    on the next word)."""
    d = lambda a: ram_data(a, pat)   # noqa: E731
    cyc = [ram_cyc(a, d(a), 1, words[k - 1]) for k, a in enumerate(words)]
    cyc += [ram_cyc(words[(k + 1) % len(words)], ~d(words[(k + 1) % len(words)]), 0, a)
            for k, a in enumerate(words)]
    return cyc + [ram_cyc(3, ~d(3), 0, 0)] * 2


def ram_today(c: int, n: int = 64) -> list[dict]:
    """Today's access: address bits 1..7 a constant on both ports, bit 0 a pad on the write
    port and its complement on the read port, even / odd data bits from two pads, C by the
    config index (write width, read width, C4 = 1, output register)."""
    rng = random.Random(300 + c)
    wrc, rdc, c5 = c % 3, (c // 3) % 3, (c // 9) % 2
    cb = (wrc >> 1) | ((wrc & 1) << 1) | ((rdc >> 1) << 2) | ((rdc & 1) << 3) | (1 << 4) | (c5 << 5)
    hi = (c % 128) << 1
    out = []
    for _ in range(n):
        p, e, o = rng.randrange(2), rng.randrange(2), rng.randrange(2)
        d = sum((e if i % 2 == 0 else o) << i for i in range(32))
        out.append(ram_cyc(hi | p, d, 1, hi | (p ^ 1), cb, c4=1))
    return out


RAM_MODES = [   # (C bits, C0 = bit 0 .. C5 = bit 5; OutPass registered; InPass registered)
    (0, 0, 0), (0, 1, 0), (0, 0, 1), (1 << 4, 0, 0), (1 << 5, 0, 0), (1 << 1, 0, 0), (1 << 0, 0, 0),
    (1 << 3, 0, 0), (1 << 2, 0, 0), (0b110011, 1, 1), (0b011100, 0, 0), (0b101010, 1, 0)]


def ram_random(c: int, cb: int, n: int = 48) -> list[dict]:
    """Random traffic on nine words, the read address never the write address."""
    rng = random.Random(400 + c)
    words = [0, 1, 2, 4, 8, 16, 32, 64, 128]
    out = []
    for _ in range(n):
        wa = rng.choice(words)
        ra = rng.choice([w for w in words if w != wa])
        out.append(ram_cyc(wa, rng.getrandbits(32), int(rng.randrange(4) > 0), ra, cb, c4=(cb >> 4) & 1))
    return out


def ram_modes(c: int, n: int = 56) -> list[dict]:
    """The C pins as vector-controlled signals: nine full-width writes, then random traffic
    with random write width, read width, always-write and output-register bits per cycle."""
    rng = random.Random(450 + c)
    words = [0, 1, 2, 4, 8, 16, 32, 64, 128]
    out = [ram_cyc(a, rng.getrandbits(32), 1, words[k - 1]) for k, a in enumerate(words)]
    for _ in range(n):
        wa = rng.choice(words)
        ra = rng.choice([w for w in words if w != wa])
        cb = rng.getrandbits(6) if rng.randrange(3) else 0
        out.append(ram_cyc(wa, rng.getrandbits(32), int(rng.randrange(4) > 0), ra, cb, c4=(cb >> 4) & 1))
    return out


def ram_set(win: tb.Win, kind: str, n: int, share: bool) -> tuple[list, list]:
    pins, outs, passb = ram_pins(win)
    shr = {}
    if share:   # one pad for the even data bits, one for the odd ones (bit 20, the WE, its own)
        shr = {f"D{i}": ("D20" if i == 20 else f"D{i % 2}") for i in range(32)}
    need = all_pairs(win)

    def one(c: int, force):
        cb, oreg, ireg = RAM_MODES[(c // 4) % len(RAM_MODES)] if kind in "MN" else (0, 0, 0)
        cconst = {f"C{i}": str((cb >> i) & 1) for i in range(6)} if kind in "PBWFZ" else {}
        if kind == "Z":   # one address bus: the read address its complement
            cconst.update({f"RA{i}": f"~WA{i}" for i in range(8)})
        pl = harness(win, pins, outs, c, {**shr, **cconst}, need, force)
        pat = RAM_PAT[c % 4] if kind != "P" else RAM_PAT[0]
        if share:
            pat = [0xFFFFFFFF, 0x55555555, 0xAAAAAAAA, 0xFFFFFFFF][c % 4] if kind != "P" else 0xFFFFFFFF
        words = [0] + [1 << i for i in range(8)]
        cyc = {"P": lambda: ram_protocol(pat), "B": lambda: ram_protocol(pat), "Z": lambda: ram_protocol_z(pat),
               "W": lambda: ram_wara(pat, words), "F": lambda: ram_wara(pat, list(range(256))),
               "M": lambda: ram_random(c, cb), "N": lambda: ram_modes(c), "T": lambda: ram_today(c)}[kind]()
        bel = {t: (passb[t]["out"] if oreg else []) + (passb[t]["in"] if ireg else []) for t in win.tiles}
        stim = make_stim(win, f"{kind}{c:02d}", pl, cyc, 6000 + c, bel)
        return stim, meta_of(pl, c, cyc, need, pins, mode=[cb, oreg, ireg])
    return build(n, need, one)


# ---------------------------------------------------------------- DSP supertile

def dsp_pins(win: tb.Win) -> tuple[list, list]:
    ff = win.ctx.ff
    bot = next(t for t, w in win.tiles.items() if w.typ == "DSP_bot")
    gt = win.tiles[bot].gt
    pins, outs = [], []
    for net, pin in gt.bel_in.items():
        if "MULADD" not in pin:
            continue
        name = pin.split(".", 1)[1]
        name = "clr" if name.startswith("clr") else name
        mx = pin_mux(win, ff.canon(bot, net))
        if mx is not None:
            pins.append((mx[0], mx[1], name))
    for net, pin in gt.bel_out.items():
        if "MULADD" in pin:
            outs.append(ff.canon(bot, net))
    return pins, outs


DSP_SHARE = {**{f"A{i}": ("A0" if i == 0 else "Ah") for i in range(8)},
             **{f"B{i}": ("B0" if i == 0 else "Bh") for i in range(8)},
             **{f"C{i}": ("Ce" if i % 2 == 0 else "Co") for i in range(20)}}


def dsp_cyc(a: int, b: int, cc: int, clr: int = 0) -> dict:
    d = {**bits("A", a, 8), **bits("B", b, 8), **bits("C", cc, 20), "clr": clr}
    d.update({"Ah": (a >> 1) & 1, "Bh": (b >> 1) & 1, "Ce": cc & 1, "Co": (cc >> 1) & 1})
    return d


def dsp_harness_cycles(c: int, shared: bool, clr: bool = False, n_rand: int = 8) -> list[dict]:
    """Q = C with A = 0; Q = A with B = 1, C = 0; Q = B with A = 1, C = 0; then products. Shared
    pads: A = {Ah on bits 1..7, A0}, B = {Bh, B0}, C = {Ce even bits, Co odd bits}."""
    rng = random.Random(500 + c)
    full = lambda lo, hi, n: sum(((lo if i == 0 else hi) << i) for i in range(n))   # noqa: E731
    alt = lambda e, o: sum(((e if i % 2 == 0 else o) << i) for i in range(20))   # noqa: E731
    cyc = [dsp_cyc(0, 0, alt(e, o)) for e, o in ((0, 0), (1, 1), (1, 0), (0, 1))]   # Q = C
    for lo, hi in ((0, 0), (1, 1), (1, 0), (0, 1)):   # Q = A (B = 1), Q = B (A = 1)
        cyc.append(dsp_cyc(full(lo, hi, 8), 1, 0))
        cyc.append(dsp_cyc(1, full(lo, hi, 8), 0))
    for _ in range(n_rand):
        if shared:
            a, b = full(rng.randrange(2), rng.randrange(2), 8), full(rng.randrange(2), rng.randrange(2), 8)
            cc = alt(rng.randrange(2), rng.randrange(2))
        else:
            a, b, cc = rng.getrandbits(8), rng.getrandbits(8), rng.getrandbits(20)
        cyc.append(dsp_cyc(a, b, cc))
    if clr:   # ACCout: Q = ACC, the registered sum; clr = 1 loads 0
        cyc = [dict(x, clr=1 if k % 5 == 3 else 0) for k, x in enumerate(cyc)]
        cyc += [dict(cyc[-1], clr=0)] * 2
    return cyc


def dsp_today(c: int, n: int = 64) -> list[dict]:
    rng = random.Random(600 + c)
    return [dsp_cyc(rng.getrandbits(8), rng.getrandbits(8), rng.getrandbits(20), rng.randrange(2)) for _ in range(n)]


def dsp_set(win: tb.Win, kind: str, n: int, share: bool) -> tuple[list, list]:
    pins, outs = dsp_pins(win)
    bot = next(t for t, w in win.tiles.items() if w.typ == "DSP_bot")
    need = all_pairs(win)
    shared = kind in ("H", "K")

    def one(c: int, force):
        pl = harness(win, pins, outs, c, DSP_SHARE if shared else None, need, force)
        cyc = {"H": lambda: dsp_harness_cycles(c, True), "I": lambda: dsp_harness_cycles(c, False),
               "K": lambda: dsp_harness_cycles(c, True, clr=True),
               "J": lambda: dsp_harness_cycles(c, False, clr=True), "T": lambda: dsp_today(c)}[kind]()
        bel = {bot: (5,)} if kind in ("K", "J") else None   # MULADD ConfigBits[5]: ACCout
        stim = make_stim(win, f"{kind}{c:02d}", pl, cyc, 7000 + c, bel)
        return stim, meta_of(pl, c, cyc, need, pins)
    return build(n, need, one)


SETS = {"rf": rf_set, "ram": ram_set, "dsp": dsp_set}


# ---------------------------------------------------------------- replay of a routed run

BLOCK = ("RegFile", "RAM_IO", "DSP_top", "DSP_bot")


def trace_nets(ff) -> list[str]:
    nets = set()
    for t, typ in ff.types.items():
        if typ in BLOCK:
            nets |= {ff.canon(t, n) for n in ff.gen[typ].tile_inputs}
    return sorted(nets)


_T: dict = {}


def _trace_one(c: int):
    from fabtest.model import fabric
    from fabtest.sim import stimuli
    ff, data, nets, out = _T["ff"], _T["data"], _T["nets"], _T["out"]
    dst = out / f"c{c:03d}.npz"
    if dst.exists():
        return c, 0.0
    t0 = time.time()
    sels, _order, luts = stimuli.config_setup(ff, data, c)
    vecs = stimuli.config_vectors(ff, data, c, sels)
    pre = np.full((len(vecs), len(nets)), 2, dtype=np.uint8)
    post = np.full((len(vecs), len(nets)), 2, dtype=np.uint8)

    def val(v, n):
        x = v.get(n)
        return 2 if x is None or (x[0] and x[1]) else x[0]

    def tr(k, a, b):
        pre[k] = [val(a, n) for n in nets]
        post[k] = [val(b, n) for n in nets]
    fabric.seq_expected(ff, sels, None, vecs, luts, partial=True, trace=tr)
    tmp = out / f"c{c:03d}.tmp.npz"
    np.savez_compressed(tmp, pre=pre, post=post)
    tmp.replace(dst)
    return c, time.time() - t0


def trace(ctx, run: Path, jobs: int) -> None:
    """Model values (0 / 1 / 2 = X) at every block tile's border, before and after each clock,
    for every config of a routed run: results/sm0/tiles/trace_<run>/c<k>.npz."""
    from multiprocessing import Pool
    data = json.loads((run / "configs.json").read_text())
    out = OUT / f"trace_{run.name}"
    out.mkdir(parents=True, exist_ok=True)
    nets = trace_nets(ctx.ff)
    (out / "nets.json").write_text(json.dumps(nets))
    _T.update(ff=ctx.ff, data=data, nets=nets, out=out)
    with Pool(jobs) as pool:   # fork: the model is shared
        for c, dt in pool.imap_unordered(_trace_one, range(len(data["configs"]))):
            print(f"  trace config {c}: {dt:.0f} s", flush=True)


def replay_stims(win: tb.Win, run: Path, only=None) -> list:
    from fabtest.sim import stimuli
    ff = win.ctx.ff
    data = json.loads((run / "configs.json").read_text())
    tdir = OUT / f"trace_{run.name}"
    nets = json.loads((tdir / "nets.json").read_text())
    idx = {n: k for k, n in enumerate(nets)}
    cols = [(b, idx[n]) for n, b in win.border.items() if n in idx]
    missing = [n for n in win.border if n not in idx]
    if missing:
        print(f"  {win.tag}: {len(missing)} border nets without a trace, e.g. {missing[:3]}", flush=True)
    stims = []
    for c in range(len(data["configs"])):
        if only is not None and c not in only:
            continue
        sels, _order, _luts = stimuli.config_setup(ff, data, c)
        z = np.load(tdir / f"c{c:03d}.npz")
        pre, post = z["pre"], z["post"]
        sb = win.builder()
        sb.load({t: win.words(t, {o: k for o, k in sels[t].items() if not o.startswith("__")}) for t in win.tiles})
        for k in range(pre.shape[0]):
            for b, j in cols:
                sb.set(b, int(pre[k, j]))
            sb.step()
            sb.clk(1)
            sb.step()
            for b, j in cols:
                sb.set(b, int(post[k, j]))
            sb.clk(0)
            sb.step(1)
        stims.append(sb.stim(f"FF{c:02d}"))
    return stims


# ---------------------------------------------------------------- run / save

def run_set(win: tb.Win, tag: str, name: str, stims: list, meta: list, jobs: int, only=None) -> None:
    """only: these (flat bit, polarity) faults instead of the window's populations."""
    pops = populations(win)
    items = [(b, p, k) for k, bs in pops.items() for b in bs for p in (0, 1)]
    if only is not None:
        items = [(b, p, "sm") for b, p in sorted(only)]
        pops = {"sm": 1}
    t0 = time.time()
    keep, dropped = [], []
    for k, s in enumerate(stims):   # a mini-config whose fault-free circuit does not settle (a loop
        try:                        # closed by the fill, a forced pair or a config write in between)
            win.gold(s)
            keep.append(k)
        except RuntimeError:
            dropped.append(s.name)
    if dropped:
        print(f"  {tag}_{name}: dropped (fault-free circuit does not settle): {' '.join(dropped)}", flush=True)
        stims = [stims[k] for k in keep]
        meta = [meta[k] for k in keep] if meta else meta
    st = win.run(stims, [(b, p) for b, p, _ in items], jobs=jobs)
    OUT.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(OUT / f"{tag}_{name}.npz", bit=np.array([b for b, _, _ in items]),
                        pol=np.array([p for _, p, _ in items]), pop=np.array([k for _, _, k in items]),
                        st=st, meta=json.dumps(meta), names=np.array([s.name for s in stims]),
                        dropped=np.array(dropped, dtype="U8"),
                        steps=np.array([len(s.rows) for s in stims]))
    det = (st == "D").any(axis=1)
    msg = f"{tag}_{name}: {len(stims)} stimuli, {len(items)} faults, {time.time() - t0:.1f} s;"
    if meta and meta[0].get("need", -1) >= 0:
        msg += " uncovered pairs " + " ".join(str(m["need"]) for m in meta[::4]) + f" .. {meta[-1]['need']};"
    nf = sum(len(m.get("fail", ())) for m in meta)
    if nf:
        msg += f" harness notes {nf};"
    for k in pops:
        m = np.array([kk == k for _, _, kk in items])
        msg += f" {k} {int(det[m].sum())}/{int(m.sum())}"
    print(msg, flush=True)


def sat(win: tb.Win, tag: str, sets: str) -> None:
    """SAT check (sim/untestable.py, on the window) of the faults no listed set detects."""
    from collections import Counter
    from fabtest.sim import untestable
    det, bit, pol, pop = None, None, None, None
    for s in sets.split("+"):
        z = np.load(OUT / f"{tag}_{s}.npz")
        d = (z["st"] == "D").any(axis=1)
        det = d if det is None else det | d
        bit, pol, pop = z["bit"], z["pol"], z["pop"]
    ck = untestable.Checker(win.wnl)
    res = {}
    t0 = time.time()
    for k in np.nonzero(~det)[0]:
        r = ck.check(win.new[int(bit[k])], int(pol[k]))
        res[f"{int(bit[k])}:{int(pol[k])}"] = [r, ck.why if r == "U" else "", str(pop[k])]
    (OUT / f"{tag}_sat_{sets}.json").write_text(json.dumps(res))
    print(f"{tag} sat {sets}: {len(res)} undetected, {time.time() - t0:.0f} s:",
          dict(Counter((v[2], v[0], v[1]) for v in res.values())), flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("tile", choices=sorted(REP) + ["trace"])
    ap.add_argument("sets", nargs="*")
    ap.add_argument("--n", type=int, default=32)
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--work", default=os.environ.get("DEMO_WORK"))
    ap.add_argument("--run", default="d2_hr")
    ap.add_argument("--inst", default="rep")
    ap.add_argument("--sampled", action="store_true",
                    help="A: only the faults of the routed run's samples (results/sm0/tiles/current.json)")
    a = ap.parse_args()
    ctx = tb.Ctx(a.work)
    run = Path(os.environ.get("SM_RES", "results")) / Path(a.work).name / a.run
    if a.tile == "trace":
        trace(ctx, run, a.jobs)
        return
    if a.sets and a.sets[0] == "sat":
        sat(window(ctx, a.tile), a.tile, a.sets[1])
        return
    if a.sets and a.sets[0] == "A":
        names = [None] if a.inst == "rep" else [x[0] for x in instances(ctx, a.tile)] if a.inst == "all" \
            else a.inst.split(",")
        rows = json.loads((OUT / "current.json").read_text())["sampled_sm_rows"] if a.sampled else []
        for nm in names:
            win = window(ctx, a.tile, xin=True, inst=nm)
            t0 = time.time()
            stims = replay_stims(win, run)
            print(f"  {win.tag}: {len(stims)} replay stimuli built in {time.time() - t0:.0f} s", flush=True)
            only = {(r[4], r[5]) for r in rows if r[2] == a.tile and r[3] == nm} if a.sampled else None
            run_set(win, a.tile, f"A{'s' if a.sampled else ''}_{a.run}" + (f"_{nm}" if nm else ""), stims, [],
                    a.jobs, only)
        return
    win = window(ctx, a.tile)
    for s in a.sets:
        share = s[-1] if len(s) > 1 and s[-1] in "sz" else ""
        stims, meta = SETS[a.tile](win, s[0], a.n, share)
        run_set(win, a.tile, s, stims, meta, a.jobs)


if __name__ == "__main__":
    main()
