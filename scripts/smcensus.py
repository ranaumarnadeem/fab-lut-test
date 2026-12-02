#!/usr/bin/env python3
"""Switch-matrix census of a run (read-only on the run; Stage 0 / D0 of the round-2 plan).

  python3 scripts/smcensus.py --work W --run RUN --out DIR [--miss missed_sm.csv]
          [--also-run RUN2 ...] [--jobs 4] [--configs N] [--max-faults N]

Two tables, from the model and the existing fault-simulation kernel (nothing is routed, no
fault simulation result of the run is changed; the script writes only into DIR):

(i)  per missed switch-matrix fault (--miss: a CSV with id, path, polarity and optionally
     tile_group, class, net; without it: every undetected fault of the run that lies in a
     switch-matrix mux), per config of the run, the stage counters
       sel   the config selects a code of the fault's mux that passes the fault net
       act   the fault net takes the opposite value in the fault-free machine (some step)
       own   the output of the fault's mux differs (definite 0 / 1 difference)
       pin   a BEL input pin of a non-LUT block differs (RegFile, MULADD, BlockRAM side)
       mem   a memory word differs (RegFile entry, BlockRAM cell)
       bo    block output (RegFile AD / BD, MULADD Q, BlockRAM read data): differs / X / equal
       pad   observed border output: differs / X / equal
     and one class per fault, the first that applies:
       N  no config selects a code that passes the fault
       C  selected, but the fault net never takes the opposite value there (constant)
       U  activated, but in no such config is the mux output structurally observed
          (dependency graph of the config with the BEL edges M / F / Q and EN / SR added)
       X  observed, and in every such config the effect is X at a block output or at a pad
       M  memory-frozen: where it is not X, the effect ends in a memory block (a pin of a
          RegFile / BlockRAM or a stored word differs) and the block output stays equal
       V  visible and defined in some config, yet undetected (vectors / masking)
     sub-flags: xmem (class X where a RegFile / BlockRAM pin or word differs and a block
     output goes X in the same config: a read of a word the faulty machine never wrote; the
     plan's "freeze memory words" faults land here, because X is asked before M), xonly
     (X-only by construction: the fault holds a RegFile write enable at 0 where it passes), clr
     (the MULADD clr pin, dead with the BEL config bits at 0), route_u (activated, but never
     observed in the router's own graph, which has no edge through a BEL), sibling (a select
     fault whose mux output never differs: the legs it swaps carry equal values), bel_logic
     (the fault net is BEL logic next to a mux or a source net, not in a mux), pad_unsampled
     (a pad differs before a clock edge or in a vector the stimulus does not sample).
     pad "differs" and "X" are taken on the X rectangle of the pads (see bo X, pad X below);
     a fault of the run's own miss list has no pad difference at any sample by definition.

(ii) per (tile, mux, code) of the non-LUT tiles: the configs that select it, where the mux
     output toggles (three-valued clocked model, fabric.seq_expected, the config's own
     vectors), where it is structurally observed (router view: no edge through MULADD /
     RegFile / BlockRAM; BEL view: those edges added), where the router grade
     (fab_router.grade_as_driven) shows an item, the share of vectors with X at the output;
     flags: BEL input, in Graph.reachable(), on a pin the backbone sets, constant input.
     Plus the router items of the non-LUT tiles still open after the run's configs.

Sources, per counter (all sound for what they state):
  sel   model selects + the gate netlist: the mux tree between the select latches and the mux
        output is evaluated symbolically under the config's code (does the fault net reach the
        mux output with every other data input unknown).
  act, own, pin, mem, bo differs, pad differs
        the existing kernel (fsim.c through ctypes, as sim/fastsim/powerup.py calls it:
        run_config_x with arbitrary nets as observed outputs and the per-output mismatch
        masks; fastsim.py and fsim.c are not edited). Sampled at two steps of every vector
        (inputs applied, and after the clock), the pads at the stimulus' own samples.
  bo X, pad X
        the kernel's "X seen" bit on a rectangle (outputs x steps) on which the fault-free
        machine is defined everywhere, so an X there is an X of the faulty machine only. It is
        a lower bound: an X outside the rectangle is not counted (the coverage is reported).
  toggle, X share, structural observation, items: the model.

The mux of a fault is found structurally (the select latches of every model mux are known by
name, ConfigBits[k]; the gates they reach up to their meet are the mux tree) and, where the
path names a mux (inst_cus_mux.._<mux>, <mux>_input[k], a BEL pin, a tile net), by name; the
two and pack.mux_nets / nearest_muxes are compared in the output.
"""
from __future__ import annotations

import csv
import ctypes
import hashlib
import json
import pickle
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import numpy as np  # noqa: E402

AND, OR, NOT, BUF, LATCH, DFF = 0, 1, 2, 3, 4, 5
TILE_RE = re.compile(r"^(Tile_X(\d+)Y(\d+)_\w+?\.(?:Tile_X(\d+)Y(\d+)_\w+?\.)?)(.*)$")
CFG_RE = re.compile(r"^ConfigBits\[(\d+)\]$")
CLASSES = ("N", "C", "U", "X", "M", "V")
STAGES = ("never selected", "selected, never activated", "activated, mux output never differs",
          "mux output differs, nothing further", "block pin differs, block output equal",
          "memory word differs, block output equal", "block output X", "block output differs, pad equal",
          "pad X", "pad differs")
KIND_BIT = {"RegFile": 1, "DSP": 2, "BRAM": 4}


def tile_of_prefix(m) -> tuple:
    X, Y, dx, dy = m.group(2), m.group(3), m.group(4), m.group(5)
    return (int(X) + int(dx) - 1, int(Y) + int(dy)) if dx else (int(X) - 1, int(Y))


def group_of(typ: str) -> str:
    """Report part of a tile type (the DSP supertile's two halves are one part)."""
    return "DSP" if typ.startswith("DSP") else typ


def family(typ: str, o: str, m) -> str:
    """Mux family of the report tables."""
    if m.sink == "bel_input":
        if typ == "RAM_IO":
            g = re.match(r"FAB2RAM_([A-Z])", o)
            return f"FAB2RAM_{g.group(1)}" if g else "RAM_IO pin"
        pin = (m.bel or o).split(".")[-1]
        base = re.sub(r"\d+$", "", pin) or pin
        if typ == "RegFile":
            return base
        if typ.startswith("DSP"):
            return f"DSP {base}"
        return "LUT pin" if typ == "LUT4AB" else f"{typ} pin"
    if m.sink == "jump":
        return "jump"
    g = re.match(r"^([NESW]{1,2})(\d)BEG", o)
    if g:
        return "wire 1 / 2" if g.group(2) in "12" else "long 4 / 6"
    return "other output"


# ---------------------------------------------------------------- netlist structure

class Struct:
    """The switch-matrix muxes of the model in the gate netlist.

    out[(t, o)]   net of the mux output (the meet of the gates its select latches reach)
    tree[bit]     (t, o) for every net between the first select gates and the output
    selnet[bit]   (t, o) for the select latches, their inversions and decodes
    leg[(t, o)]   per code: the netlist net the mux passes (or ("const", v), or None)
    """

    def __init__(self, nl, ff, g, cache: Path | None = None, key=None):
        self.nl, self.ff, self.g = nl, ff, g
        self.typ, self.a, self.b, self.o = nl.type.tolist(), nl.a.tolist(), nl.b.tolist(), nl.out.tolist()
        self.rd_off, self.rd_idx = nl.rd_off.tolist(), nl.rd_idx.tolist()
        self.driver = nl.driver
        self.constval = dict(zip(nl.const_net.tolist(), nl.const_val.tolist())) if nl.n_const else {}
        self.cfg: dict = defaultdict(dict)
        self.prefix: dict = {}
        self.name_of: dict = {}
        for name, b in nl.net_bit.items():
            self.name_of.setdefault(int(b), name)
            m = TILE_RE.match(name)
            if m:
                c = CFG_RE.match(m.group(6))
                if c:
                    t = tile_of_prefix(m)
                    self.cfg[t][int(c.group(1))] = int(b)
                    self.prefix[t] = m.group(1)
        self.out: dict = {}
        self.tree: dict = {}
        self.selnet: dict = {}
        self.leg: dict = {}
        self._sel: dict = {}      # (t, o) -> {net: None} select-side nets
        self._tree: dict = {}     # (t, o) -> set of tree nets
        self.fail: dict = {}
        keep = ("out", "tree", "selnet", "leg", "_sel", "_tree", "fail")
        got = None
        if cache is not None and cache.exists():
            try:
                got = pickle.loads(cache.read_bytes())
            except Exception:
                got = None
        if got is not None and got.get("key") == key:
            for k in keep:
                setattr(self, k, got[k])
        else:
            for t in ff.tiles:
                for o, m in ff.MT(t).items():
                    if m.model == "direct" or not m.sel:
                        continue
                    why = self._mux(t, o, m)
                    if why:
                        self.fail[(t, o)] = why
            if cache is not None:
                cache.write_bytes(pickle.dumps({"key": key, **{k: getattr(self, k) for k in keep}}))
        self.is_out = {b: i for i, b in self.out.items()}
        self.leg_readers: dict = defaultdict(list)   # net -> [((t, o), code)]
        for i, legs in self.leg.items():
            for k, n in enumerate(legs):
                if isinstance(n, int):
                    self.leg_readers[n].append((i, k))

    def readers(self, n: int):
        return self.rd_idx[self.rd_off[n]:self.rd_off[n + 1]]

    def _mux(self, t, o, m) -> str:
        typ, a, b, out = self.typ, self.a, self.b, self.o
        S: dict = {}
        for s in m.sel:
            n = self.cfg[t].get(s.tile_bit)
            if n is None:
                return "select latch not found by name"
            S[n] = None
        stack, seeds = list(S), set()
        while stack:
            n = stack.pop()
            for c in self.readers(n):
                ty = typ[c]
                if ty in (NOT, BUF) or (ty in (AND, OR) and a[c] in S and b[c] in S):
                    if out[c] not in S:
                        S[out[c]] = None
                        stack.append(out[c])
                elif ty in (AND, OR):
                    seeds.add(c)
        seeds = sorted(c for c in seeds if out[c] not in S)
        if not seeds:
            return "no gate reads the select latches"
        chains = []
        for c in seeds:
            ch, n = [], out[c]
            for _ in range(40):
                ch.append(n)
                r = self.readers(n)
                if len(r) != 1 or typ[r[0]] > BUF:
                    break
                n = out[r[0]]
            chains.append(ch)
        common = set(chains[0]).intersection(*chains[1:])
        if not common:
            return "the select gates do not meet"
        outn = next(n for n in chains[0] if n in common)
        T = set()
        for ch in chains:
            T.update(ch[:ch.index(outn) + 1])
        i = (t, o)
        for n in T:
            if n in self.tree and self.tree[n] != i:
                return f"tree overlaps {self.tree[n]}"
        for n in T:
            self.tree[n] = i
        for n in S:
            self.selnet[n] = i
        self.out[i], self._sel[i], self._tree[i] = outn, S, T
        self.leg[i] = [self.passes(i, k) for k in range(m.fan_in)]
        return ""

    def _selvals(self, i, k: int) -> dict:
        t, o = i
        m = self.ff.MT(t)[o]
        vals = {self.cfg[t][tb]: v for tb, v in m.code_for(k).items()}
        typ, a, b = self.typ, self.a, self.b
        S = self._sel[i]

        def sv(n):
            if n in vals:
                return vals[n]
            c = self.driver[n]
            ty = typ[c]
            if ty == BUF:
                r = sv(a[c])
            elif ty == NOT:
                r = 1 - sv(a[c])
            elif ty == AND:
                r = sv(a[c]) & sv(b[c])
            else:
                r = sv(a[c]) | sv(b[c])
            vals[n] = r
            return r
        for n in S:
            sv(n)
        return vals

    def passes(self, i, k: int, fx: int | None = None):
        """What the mux output is under code k with every data input unknown: a leg net (int),
        ("const", v), "F" (the fault net fx, when given), ("not", x) or None (unknown)."""
        vals = self._selvals(i, k)
        T = self._tree[i]
        typ, a, b = self.typ, self.a, self.b
        memo: dict = {}

        def neg(v):
            if v in (0, 1):
                return 1 - v
            if v is None:
                return None
            return v[1] if isinstance(v, tuple) and v[0] == "not" else ("not", v)

        def ev(n):
            if n == fx:
                return "F"
            if n in vals:
                return vals[n]
            if n not in T:
                cv = self.constval.get(n)
                return cv if cv in (0, 1) else ("L", n)
            if n in memo:
                return memo[n]
            c = self.driver[n]
            ty = typ[c]
            if ty == BUF:
                r = ev(a[c])
            elif ty == NOT:
                r = neg(ev(a[c]))
            else:
                x, y = ev(a[c]), ev(b[c])
                dom, idn = (0, 1) if ty == AND else (1, 0)
                if x == dom or y == dom:
                    r = dom
                elif x == idn:
                    r = y
                elif y == idn:
                    r = x
                else:
                    r = x if x == y else None
            memo[n] = r
            return r
        r = ev(self.out[i])
        if r in (0, 1):
            return ("const", r)
        if isinstance(r, tuple) and r[0] == "L":
            return r[1]
        return r

    def rep(self, n: int) -> int:
        """The net behind a chain of buffers."""
        for _ in range(16):
            c = self.driver.get(n)
            if c is None or self.typ[c] != BUF:
                break
            n = self.a[c]
        return n

    def locate(self, x: int) -> dict:
        """Where a net lies relative to the switch-matrix muxes: {"pos", "mux", ...}.
        pos: tree (inside a mux, before its output), out (the mux output), sel (select side),
        wire (behind buffers of a mux output), after (at most two gates behind a mux output,
        e.g. in the pass BEL of a RAM port), bel (BEL logic that meets such a net within two
        gates: the BEL's mode bits), src (reaches mux inputs within two gates: a source net),
        none."""
        if x in self.tree:
            i = self.tree[x]
            return {"pos": "out" if self.out[i] == x else "tree", "mux": i}
        if x in self.selnet:
            return {"pos": "sel", "mux": self.selnet[x]}
        r = self.rep(x)
        if r != x and r in self.is_out:
            return {"pos": "wire", "mux": self.is_out[r]}
        m = self._behind(x)
        if m:
            return {"pos": "after", "mux": m[0], "others": m[:8]}
        # forward, two gates: BEL logic next to a mux (its mode bits), or a source of mux inputs
        muxes, readers, front, seen = [], [], [x], {x}
        for _ in range(3):
            nxt = []
            for n in front:
                readers += self.leg_readers.get(n, [])
                if n != x:
                    if n in self.tree:
                        muxes.append(self.tree[n])
                    else:
                        muxes += self._behind(n)
                for c in self.readers(n):
                    if self.typ[c] <= BUF and self.o[c] not in seen:
                        seen.add(self.o[c])
                        nxt.append(self.o[c])
            if muxes or readers:
                break
            front = nxt
        if muxes:
            return {"pos": "bel", "mux": muxes[0], "others": sorted(set(muxes))[:8]}
        if readers:
            return {"pos": "src", "mux": None, "readers": readers}
        return {"pos": "none", "mux": None}

    def _behind(self, x: int) -> list:
        """The muxes whose output is at most two gates before net x (nearest first)."""
        hits, front, seen = [], [x], {x}
        for d in range(2):
            nxt = []
            for n in front:
                c = self.driver.get(n)
                if c is None or self.typ[c] > BUF:
                    continue
                for p in ((self.a[c],) if self.typ[c] in (NOT, BUF) else (self.a[c], self.b[c])):
                    if p in seen:
                        continue
                    seen.add(p)
                    if p in self.is_out:
                        hits.append((d, self.is_out[p]))
                    elif p not in self.selnet and p not in self.tree:
                        nxt.append(p)
            if hits or not nxt:
                break
            front = nxt
        return [h[1] for h in sorted(hits)]


def name_mux(ff, path: str):
    """The mux a fault path names, or None: (tile, mux, how). how: internal (a net inside
    inst_cus_mux.._<mux>), input (<mux>_input[k]), output (switch_matrix.<mux>), pin (a BEL pin
    the mux drives), net (the tile net of the mux), pass (the RAM side of an OutPass BEL)."""
    m = TILE_RE.match(path)
    if not m:
        return None
    t, rest = tile_of_prefix(m), m.group(6)
    if t not in ff.types:
        return None
    mt = ff.MT(t)
    g = re.match(r"^Inst_\w+?_switch_matrix\.(.*)$", rest)
    if g:
        r = g.group(1)
        h = re.match(r"^inst_cus_mux\d+_(?:buf_)?(.+?)\.", r)
        if h and h.group(1) in mt:
            return t, h.group(1), "internal"
        h = re.match(r"^(\w+)_input\[(\d+)\]$", r)
        if h and h.group(1) in mt:
            return t, h.group(1), "input"
        if r in mt:
            return t, r, "output"
        return None
    h = re.match(r"^(Inst_\w+)\.(\w+?)(?:\[(\d+)\])?$", rest)
    if h:
        inst, pin, k = h.groups()
        for cand in ([f"{inst}.{pin}{k}"] if k is not None else [f"{inst}.{pin}", f"{inst}.{pin}0"]):
            for o, mm in mt.items():
                if getattr(mm, "bel", "") == cand and mm.sink == "bel_input":
                    return t, o, "pin"
        return None
    for o, mm in mt.items():
        if mm.net == rest:
            return t, o, "net"
    h = re.match(r"^(FAB2RAM_\w+)_O(\d)$", rest)
    if h and f"{h.group(1)}_I{h.group(2)}" in mt:
        return t, f"{h.group(1)}_I{h.group(2)}", "pass"
    return None


# ---------------------------------------------------------------- model census (per config)

_W: dict = {}   # worker globals (fork)


def _reach(ops, ff, luts, bel: bool) -> set:
    """Nets from which a border output is reachable in the config's dependency graph.
    Router view (bel False): muxes, wires, LUT inputs -> output (also through the flop);
    BEL view: also MULADD inputs -> Q, RegFile address / data / write address / enable ->
    read data, BlockRAM pins -> read data, and EN / SR -> the flop."""
    from fabtest.model import fabric
    from fabtest.model import sm_configs as sc
    flop_of = {ff.canon(t, f"L{x}_O"): (t, x) for t in ff.lut_tiles for x in sc.LUTS}
    rf = getattr(ff, "rf_pins", {})
    br = getattr(ff, "bram_pins", {})
    pred = {}
    for n, op, a in ops:
        if op in ("b", "n"):
            d = [a]
        elif op in ("x", "m", "s"):
            d = list(a)
        elif op == "l":
            d = list(a[0])
        elif op == "q":
            t, x = flop_of[n]
            d = list(fabric.lut_index_nets(ff, t, x, luts[t][x][1]))
            if bel:
                d += [ff.canon(t, f"L{x}_SR"), ff.canon(t, f"L{x}_EN")]
        elif op == "M":
            d = list(a[0]) if bel else []
        elif op == "F":
            d = []
            if bel:
                p = rf[a[1][0]]
                d = list(a[0]) + list(p["W"]) + [p["en"]]
        elif op == "Q":
            d = []
            if bel:
                p = br[a[1][0]]
                d = list(p["wr_data"]) + list(p["wr_addr"]) + list(p["rd_addr"]) + list(p["C"])
        else:
            d = []
        pred[n] = d
    seen, stack = set(ff.border_out), list(ff.border_out)
    while stack:
        n = stack.pop()
        for p in pred.get(n, ()):
            if p not in seen:
                seen.add(p)
                stack.append(p)
    return seen


def _model_config(c: int) -> dict:
    from fabtest.model import fabric
    from fabtest.patterns.config import fab_router as fr
    from fabtest.sim import stimuli
    ff, data, muxl, nets, only = _W["ff"], _W["data"], _W["muxl"], _W["nets"], _W["only"]
    t0 = time.time()
    sels, _order, luts = stimuli.config_setup(ff, data, c)
    vecs = stimuli.config_vectors(ff, data, c, sels)
    nm = len(muxl)
    seen = bytearray(nm)        # bit 0: a 0 seen, bit 1: a 1 seen
    xc = [0] * nm

    def trace(_k, pre, post):
        for j, n in enumerate(nets):
            h, l = post[n]
            if h and l:
                xc[j] += 1
            elif h:
                seen[j] |= 2
            else:
                seen[j] |= 1
            h, l = pre[n]
            if h and not l:
                seen[j] |= 2
            elif l and not h:
                seen[j] |= 1
    fabric.seq_expected(ff, sels, None, vecs, luts, partial=True, trace=trace)
    ops = ff.ops(sels, luts)
    rr, rb = _reach(ops, ff, luts, False), _reach(ops, ff, luts, True)
    codes = [sels[t].get(o, 0) if ff.MT(t)[o].model != "direct" else 0 for t, o in muxl]
    plain = {t: dict(data["configs"][c].get(ff.tn(t), {})) for t in ff.tiles}
    shown = fr.grade_as_driven(ff, plain, only=only)
    pos = _W["pos"]
    items = {pos[(t, o)]: sorted(map(str, v)) for (t, o, _k), v in shown.items() if v and (t, o) in pos}
    return {"c": c, "codes": codes, "tog": bytes(1 if s == 3 else 0 for s in seen), "seen": bytes(seen), "x": xc,
            "nv": len(vecs), "obs_r": bytes(1 if n in rr else 0 for n in nets),
            "obs_b": bytes(1 if n in rb else 0 for n in nets), "items": items, "s": round(time.time() - t0, 1)}


def model_stage(ff, data, muxl, only, cfgs, jobs: int) -> list:
    import multiprocessing as mp
    _W.update(ff=ff, data=data, muxl=muxl, only=only, pos={i: j for j, i in enumerate(muxl)},
              nets=[ff.canon(t, ff.MT(t)[o].net) for t, o in muxl])
    if jobs <= 1:
        return [_model_config(c) for c in cfgs]
    with mp.get_context("fork").Pool(jobs) as pool:
        out = []
        for r in pool.imap(_model_config, cfgs):
            print(f"  model FF{r['c']:02d} ({r['s']} s)", flush=True)
            out.append(r)
    return out


# ---------------------------------------------------------------- kernel

class Kern:
    """The fault-simulation kernel with any nets as observed outputs (as powerup.PowerUp.run)."""

    def __init__(self, nl, limit_factor: int = 200):
        from fabtest.sim.fastsim import fastsim
        self._p = fastsim._p
        self.lib = fastsim.build_lib()
        self.lib.run_config.restype = ctypes.c_int
        self.lib.run_config_x.restype = ctypes.c_int
        self.nl, self.limit = nl, limit_factor * nl.n_cells

    def run(self, rows, in_nets, sample, out_nets, faults, detmap: bool = False):
        """faults: [(net, polarity)] (at most 1023). Returns (res per lane, gold [samples,
        outs] of the fault-free lane (2 = X), det [outs, W] or None)."""
        nl, _p = self.nl, self._p
        W = max(1, (len(faults) + 1 + 63) // 64)
        if W > 16:
            raise ValueError("at most 1023 faults per kernel call")
        fnet = np.array([b for b, _ in faults] or [0], dtype=np.int32)
        fpol = np.array([p for _, p in faults] or [0], dtype=np.int32)
        out_nets = np.ascontiguousarray(out_nets, dtype=np.int32)
        sample = np.ascontiguousarray(sample, dtype=np.uint8)
        res = np.zeros(64 * W, dtype=np.uint8)
        ns = int(sample.sum())
        gold = np.zeros(max(1, ns * len(out_nets)), dtype=np.uint8)
        head = (nl.n_nets, nl.n_cells, W, _p(nl.type), _p(nl.a), _p(nl.b), _p(nl.c), _p(nl.out),
                _p(nl.rank), _p(nl.rd_off), _p(nl.rd_idx), _p(nl.dff_slot), nl.n_dff,
                _p(nl.const_net), _p(nl.const_val), nl.n_const,
                len(in_nets), _p(in_nets), rows.shape[0], _p(rows), _p(sample), len(out_nets), _p(out_nets),
                len(faults), _p(fnet), _p(fpol), _p(res), _p(gold), ctypes.c_long(self.limit))
        det = None
        if detmap:
            det = np.zeros((max(1, len(out_nets)), W), dtype=np.uint64)
            z32 = np.zeros(1, dtype=np.int32)
            z64 = np.zeros((1, W), dtype=np.uint64)
            rc = self.lib.run_config_x(*head, 0, _p(z32), _p(z64), _p(z64), _p(z64),
                                       None, 0, None, None, None, None, _p(det))
        else:
            rc = self.lib.run_config(*head)
        if rc != 0:
            raise RuntimeError("the fault-free lane did not settle")
        return res, gold[:ns * len(out_nets)].reshape(ns, len(out_nets)), det


def rectangle(defined: np.ndarray) -> tuple[int, np.ndarray, float]:
    """The suffix of the samples and the outputs defined on all of it with the largest area:
    (first sample, output mask, share of the defined cells it covers)."""
    ns, no = defined.shape
    if not ns or not no:
        return 0, np.zeros(no, dtype=bool), 0.0
    ok = np.ones(no, dtype=bool)
    best = (0, ns, ok & False)
    for s in range(ns - 1, -1, -1):
        ok = ok & defined[s]
        area = int(ok.sum()) * (ns - s)
        if area > best[0]:
            best = (area, s, ok.copy())
    tot = int(defined.sum())
    return best[1], best[2], (best[0] / tot if tot else 0.0)


def lanes_of(detrow: np.ndarray, n: int) -> np.ndarray:
    """Fault indices (0 .. n - 1) whose lane bit is set in a det row [W]."""
    bits = np.unpackbits(detrow.view(np.uint8), bitorder="little")[1:n + 1]
    return np.nonzero(bits)[0]


def kernel_config(K: dict, c: int) -> dict:
    """The stage counters of every fault under config c (see the module docstring)."""
    from fabtest.sim import stimuli
    ff, data, nl, kern, faults = K["ff"], K["data"], K["nl"], K["kern"], K["faults"]
    t0 = time.time()
    st = stimuli.build_stim(ff, data, c)
    if list(st.out_names) != K["pad_names"]:
        raise RuntimeError(f"FF{c:02d} observes other outputs than the first config")
    rows = np.ascontiguousarray(st.rows, dtype=np.uint8)
    ncfg = rows.shape[0] - 3 * ff.NS
    in_nets = np.array([nl.port_bits[n] for n in st.in_names], dtype=np.int32)
    nf = len(faults)
    samp = np.zeros(rows.shape[0], dtype=np.uint8)
    samp[ncfg::3] = 1
    samp[ncfg + 2::3] = 1
    outs, sl = K["outs"], K["slices"]
    res, gold, det = kern.run(rows, in_nets, samp, outs, faults, detmap=True)
    dead = (res[1:nf + 1] & 4) != 0
    act = np.zeros(nf, dtype=bool)
    g_f = gold[:, sl["fault"][0]:sl["fault"][1]]
    for j, (col, pol) in enumerate(K["fcol"]):
        act[j] = bool((g_f[:, col] == 1 - pol).any())
    own = np.zeros(nf, dtype=bool)
    for j, col in enumerate(K["owncol"]):
        if col is not None:
            own[j] = bool((int(det[sl["own"][0] + col, (j + 1) >> 6]) >> ((j + 1) & 63)) & 1)
    pin = np.zeros(nf, dtype=np.uint8)
    mem = np.zeros(nf, dtype=np.uint8)
    bod = np.zeros(nf, dtype=np.uint8)
    for name, arr in (("pin", pin), ("mem", mem), ("bout", bod)):
        a, b = sl[name]
        kinds = K["kinds"][name]
        hit = np.nonzero(det[a:b].any(axis=1))[0]
        for r in hit:
            arr[lanes_of(det[a + r], nf)] |= kinds[r]
    # block outputs: X of the faulty machine where the fault-free one is defined (a rectangle)
    a, b = sl["bout"]
    s0, okb, covb = rectangle(gold[:, a:b] != 2)
    box = np.zeros(nf, dtype=bool)
    if okb.any():
        sb = np.zeros_like(samp)
        idx = np.nonzero(samp)[0][s0:]
        sb[idx] = 1
        rb, _g, _d = kern.run(rows, in_nets, sb, outs[a:b][okb], faults)
        box = (rb[1:nf + 1] & 2) != 0
    # pads: the fault-free values at the stimulus' own samples come from the first run (the
    # sampled step of vector k is its after-the-clock step); the rectangle run gives D and X
    # of the faulty lanes there. padany: a definite pad difference at any of the two steps of
    # any vector (also where the stimulus does not sample).
    pads = K["pads"]
    a, b = sl["pad"]
    padany = np.zeros(nf, dtype=bool)
    for r in np.nonzero(det[a:b].any(axis=1))[0]:
        padany[lanes_of(det[a + r], nf)] = True
    flagged = np.nonzero(st.sample[ncfg + 2::3])[0]
    gp = gold[2 * flagged + 1, a:b]
    s0, okp, covp = rectangle(gp != 2)
    padd = np.zeros(nf, dtype=bool)
    padx = np.zeros(nf, dtype=bool)
    if okp.any():
        sp = np.zeros_like(samp)
        idx = np.nonzero(st.sample)[0][s0:]
        sp[idx] = 1
        rx, _g, _d = kern.run(rows, in_nets, sp, pads[okp], faults)
        padx = (rx[1:nf + 1] & 2) != 0
        padd = (rx[1:nf + 1] & 1) != 0
    gb = gold[:, sl["bout"][0]:sl["bout"][1]]
    return {"c": c, "act": act, "own": own, "pin": pin, "mem": mem, "bod": bod, "box": box & (bod == 0),
            "padd": padd, "padx": padx & ~padd, "padany": padany, "dead": dead,
            "bout_x": float((gb == 2).mean()) if gb.size else 0.0, "pad_x": float((gp == 2).mean()) if gp.size else 0.0,
            "rect_bout": round(covb, 3), "rect_pad": round(covp, 3), "samples": int(st.sample.sum()),
            "muxgold": gold[:, sl["chk"][0]:sl["chk"][1]] if K.get("check") and c in K["check"] else None,
            "s": round(time.time() - t0, 1)}


# ---------------------------------------------------------------- census

def load_run(work: Path, run: Path):
    from fabtest import pipeline
    from fabtest import spec as specmod
    from fabtest.patterns.config import fab_router as fr
    from fabtest.sim.fastsim import fastsim
    spec = specmod.load(work)
    ff = pipeline.model(spec)
    pipeline.apply_caps(ff, spec)
    g = fr.Graph(ff)
    nl = fastsim.Netlist("fabtest", work / "synth" / "netlist.json")
    data = json.loads((run / "configs.json").read_text())
    return spec, ff, g, nl, data


def canon_bits(S: Struct, g) -> tuple[dict, dict]:
    """Model net -> netlist net: from the mux outputs, and from the legs of the muxes that
    read it (behind buffers). Returns (bit of a model net, statistics of the cross-check)."""
    ff = S.ff
    real_out = {g.net_of[i]: i for i in S.out}
    bit: dict = {n: S.out[i] for n, i in real_out.items()}
    stat = Counter()

    def root(n):
        for _ in range(64):
            if n in real_out:
                return n
            p = g.fixed_pred.get(n, ())
            if len(p) != 1 or any(b == n and c for b, c in g.fixed.get(p[0], ())):
                return n
            n = p[0]
        return n
    for i, legs in S.leg.items():
        t, o = i
        m = ff.MT(t)[o]
        for k, n in enumerate(legs):
            s = m.inputs[k]
            if s.kind == "const":
                want = 0 if s.port.startswith("GND") else 1
                stat["const ok" if n == ("const", want) else "const differs"] += 1
                continue
            if not isinstance(n, int):
                stat["leg unresolved"] += 1
                continue
            cn = ff.canon(t, s.net)
            r = root(cn)
            if r in real_out:
                same = S.rep(n) == S.rep(S.out[real_out[r]])
                stat["leg = source mux output" if same else "leg differs from source mux output"] += 1
                if not same:
                    S.fail.setdefault(i, f"leg {k} is not the output of {real_out[r]}")
            else:
                old = bit.get(r)
                if old is None:
                    bit[r] = n
                    stat["source net from a leg"] += 1
                elif S.rep(old) != S.rep(n):
                    stat["source net: legs disagree"] += 1
            if cn not in bit:
                bit[cn] = n
    return bit, stat


def read_misses(path: Path) -> list[dict]:
    with path.open() as fh:
        return list(csv.DictReader(fh))


def run_rows(run: Path) -> list[dict]:
    from fabtest import pipeline
    return pipeline._rows(run / "faultsim")


def undetected_ids(rows: list[dict]) -> list[dict]:
    cols = [c for c in rows[0] if c not in ("id", "path", "polarity")]
    return [r for r in rows if not any(r[c] == "D" for c in cols)]


def fault_nets(work: Path, ids: set) -> dict:
    out = {}
    with (work / "synth" / "faults.csv").open() as fh:
        for f in csv.DictReader(fh):
            if f["id"] in ids:
                out[f["id"]] = f["net"]
    return out


def first_detections(runs: list[Path], spec, non_lut_types) -> dict:
    """Per config: faults first detected by it (drop mode: the only D of a row), all and in
    the non-LUT tiles, per run; the run's curve.json for comparison."""
    from fabtest import pipeline
    out = {}
    for run in runs:
        rows = run_rows(run)
        cols = [c for c in rows[0] if c not in ("id", "path", "polarity")]
        first, firstb = Counter(), Counter()
        multi = 0
        for r in rows:
            ds = [c for c in cols if r[c] == "D"]
            if not ds:
                continue
            multi += len(ds) > 1
            first[ds[0]] += 1
            if pipeline.part_of(spec, r["path"]) in non_lut_types:
                firstb[ds[0]] += 1
        curve = {}
        try:
            cj = json.loads((run / "faultsim" / "curve.json").read_text())
            curve = {e["config"]: e["new"] for e in cj.get("curve", [])}
        except (OSError, ValueError):
            pass
        drop = pipeline.is_drop(run / "faultsim")
        out[run.name] = {"drop": drop, "rows": len(rows), "rows_with_more_than_one_D": multi,
                         "first": {c: first[c] for c in cols}, "first_non_lut": {c: firstb[c] for c in cols},
                         "curve_new": curve, "curve_equal": all(curve.get(c, first[c]) == first[c] for c in cols) if curve else None,
                         "only": ({cols[-1]: first[cols[-1]]} if drop else
                                  {c: sum(1 for r in rows if [x for x in cols if r[x] == "D"] == [c]) for c in cols})}
    return out


def census(work: Path, run: Path, out: Path, miss: Path | None = None, also: list | None = None,
           jobs: int = 4, n_cfg: int | None = None, max_faults: int | None = None, check_cfgs=(0,),
           reuse: bool = True) -> dict:
    from fabtest import pipeline
    from fabtest.model import fabric
    from fabtest.patterns.config import pack as pk
    t0 = time.time()
    out.mkdir(parents=True, exist_ok=True)
    spec, ff, g, nl, data = load_run(work, run)
    ncfg = len(data["configs"]) if n_cfg is None else min(n_cfg, len(data["configs"]))
    cfgs = list(range(ncfg))
    print(f"smcensus: {run.name}, {ncfg} configs, {nl.n_nets} nets ({time.time() - t0:.0f} s)", flush=True)
    nj = work / "synth" / "netlist.json"
    skey = [str(nj.resolve()), nj.stat().st_size, nj.stat().st_mtime_ns, nl.n_nets, 1]
    sdir = ROOT / "build" / "cache" / "smcensus"   # scratch, as the other caches under build/
    sdir.mkdir(parents=True, exist_ok=True)
    S = Struct(nl, ff, g, sdir / f"struct-{hashlib.sha1(json.dumps(skey).encode()).hexdigest()[:16]}.pkl", skey)
    bit_of, xstat = canon_bits(S, g)
    n_real = sum(1 for t in ff.tiles for m in ff.MT(t).values() if m.model != "direct" and m.sel)
    print(f"  muxes in the netlist: {len(S.out)} of {n_real} ({len(S.fail)} failed), cross-check {dict(xstat)} "
          f"({time.time() - t0:.0f} s)", flush=True)

    # ---- the faults
    rows = None
    if miss is not None:
        mrows = read_misses(miss)
    else:
        rows = run_rows(run)
        mrows = undetected_ids(rows)
    ids = {r["id"] for r in mrows}
    nets = {r["id"]: r["net"] for r in mrows if r.get("net")}
    if len(nets) < len(ids):
        nets.update(fault_nets(work, ids - set(nets)))
    mux_pk = pk.mux_nets(nl)
    F = []
    for r in mrows:
        x = int(nl.net_bit[nets[r["id"]]])
        loc = S.locate(x)
        if miss is None and loc["pos"] in ("src", "none"):
            continue
        nm = name_mux(ff, r["path"])
        near = sorted(pk.nearest_muxes(nl, mux_pk, x))
        F.append({"id": r["id"], "path": r["path"], "pol": int(r["polarity"]), "bit": x, "loc": loc,
                  "name": nm, "pack": near, "row": r})
    if max_faults:
        F = F[:max_faults]
    nf = len(F)
    print(f"  {nf} faults; positions {dict(Counter(f['loc']['pos'] for f in F))}", flush=True)

    # ---- the muxes of the census: every mux of the non-LUT tiles, and the faults' own
    other = [t for t in ff.tiles if ff.types[t] not in ("LUT4AB", "W_IO")]
    muxl = [(t, o) for t in other for o in ff.MT(t)]
    only = list(muxl)
    seen = set(muxl)
    for f in F:
        for i in [f["loc"]["mux"]] + [a for a, _k in f["loc"].get("readers", ())]:
            if i is not None and i not in seen:
                seen.add(i)
                muxl.append(i)
                only.append(i)
    pos = {i: j for j, i in enumerate(muxl)}

    # ---- model stage
    key = {"configs": pipeline.cfg_shas(data)[:ncfg], "muxl": len(muxl), "v": 3}
    mfile = out / "model.pkl"
    M = None
    if reuse and mfile.exists():
        try:
            got = pickle.loads(mfile.read_bytes())
            if got["key"] == key and got["muxl"] == muxl:
                M = got["M"]
        except Exception:
            M = None
    if M is None:
        M = model_stage(ff, data, muxl, only, cfgs, jobs)
        mfile.write_bytes(pickle.dumps({"key": key, "muxl": muxl, "M": M}))
    print(f"  model stage done ({time.time() - t0:.0f} s)", flush=True)

    # ---- kernel stage
    reach = g.reachable()
    blk = {"RegFile": "RegFile", "DSP_bot": "DSP", "DSP_top": "DSP", "RAM_IO": "BRAM"}
    pins, pin_kind, pin_name = [], [], []
    bouts, bout_kind, bout_name = [], [], []
    for t in other:
        gt = ff.generic(t)
        kind = KIND_BIT.get(blk.get(ff.types[t], ""), 0)
        if not kind:
            continue
        for o, m in gt.muxes.items():
            if m.sink != "bel_input":
                continue
            b = bit_of.get(ff.canon(t, m.net))
            if b is None and m.model == "direct":
                b = bit_of.get(ff.canon(t, m.inputs[0].net))
            if b is not None:
                pins.append(b)
                pin_kind.append(kind)
                pin_name.append(f"{ff.tn(t)}/{o}")
        for n in gt.bel_out:
            b = bit_of.get(ff.canon(t, n))
            if b is not None:
                bouts.append(S.rep(b))
                bout_kind.append(kind)
                bout_name.append(f"{ff.tn(t)}/{n}")
    # block outputs proper: the BEL outputs the model computes (RegFile read data, MULADD Q,
    # BlockRAM read data); the RAM side of the OutPass BELs is a block pin, not an output
    n_belout = sum(1 for t in other if ff.types[t] in blk for n in ff.generic(t).bel_out
                   if ff.bel_ops(t).get(n, ("c",))[0] in ("F", "M", "Q"))
    mems, mem_kind = [], []
    rf_pref = {S.prefix[t] for t in getattr(ff, "rf_pins", {}) if t in S.prefix}
    macro = [m["inst"] + "." for m in spec.d["top"]["macros"]]
    for name, b in nl.net_bit.items():   # RegFile entries: named mem[word][bit] in the BEL
        m = TILE_RE.match(name)
        if m and m.group(1) in rf_pref and re.search(r"\.mem\[\d+\]\[\d+\]$", name):
            mems.append(int(b))
            mem_kind.append(KIND_BIT["RegFile"])
    mcell = any(n.startswith(p + "memory_cell.") for n in nl.store_names for p in macro)
    for k, c in enumerate(nl.store):     # macros (BlockRAM): their memory cells, else every storage element
        n = nl.store_names[k]
        if any(n.startswith(p + ("memory_cell." if mcell else "")) for p in macro):
            mems.append(int(nl.out[c]))
            mem_kind.append(KIND_BIT["BRAM"])
    fbits = sorted({f["bit"] for f in F})
    fcol = {b: j for j, b in enumerate(fbits)}
    owns = sorted({S.out[f["loc"]["mux"]] for f in F if f["loc"]["mux"] in S.out})
    ocol = {b: j for j, b in enumerate(owns)}
    chk = [S.out[i] for i in muxl if i in S.out]
    chk_mux = [i for i in muxl if i in S.out]
    from fabtest.sim import stimuli
    st0 = stimuli.build_stim(ff, data, 0)
    padl = [int(nl.port_bits[n]) for n in st0.out_names]
    parts = [("fault", fbits), ("own", owns), ("pin", pins), ("mem", mems), ("bout", bouts), ("chk", chk), ("pad", padl)]
    slices, outs, at = {}, [], 0
    for name, lst in parts:
        slices[name] = (at, at + len(lst))
        outs += lst
        at += len(lst)
    first_const = nl.n_nets - nl.n_const
    faults = [(f["bit"], f["pol"]) for f in F]
    bad = [f["id"] for f in F if not 0 <= f["bit"] < first_const]
    if bad:
        raise SystemExit(f"smcensus: fault nets on constants: {bad[:5]}")
    print(f"  kernel outputs: {len(fbits)} fault nets, {len(owns)} mux outputs, {len(pins)} block pins, "
          f"{len(mems)} memory bits, {len(bouts)} of {n_belout} block outputs", flush=True)
    # one file per config (out/kernel/cNN.pkl): an interrupted census goes on where it stopped
    shas = pipeline.cfg_shas(data)
    kbase = hashlib.sha1(json.dumps([[(f["id"], f["bit"], f["pol"]) for f in F], outs, sorted(check_cfgs), 4]).encode()).hexdigest()
    kdir = out / "kernel"
    kdir.mkdir(exist_ok=True)

    def kload(c):
        f_ = kdir / f"c{c:02d}.pkl"
        if not (reuse and f_.exists()):
            return None
        try:
            got = pickle.loads(f_.read_bytes())
        except Exception:
            return None
        return got["r"] if got.get("key") == [kbase, shas[c]] else None
    done = {c: kload(c) for c in cfgs}
    todo = [c for c in cfgs if done[c] is None]
    if todo:
        kern = Kern(nl)
        K = {"ff": ff, "data": data, "nl": nl, "kern": kern, "faults": faults,
             "outs": np.array(outs, dtype=np.int32), "slices": slices,
             "fcol": [(fcol[f["bit"]], f["pol"]) for f in F],
             "owncol": [ocol.get(S.out.get(f["loc"]["mux"])) for f in F],
             "kinds": {"pin": np.array(pin_kind or [0], dtype=np.uint8), "mem": np.array(mem_kind or [0], dtype=np.uint8),
                       "bout": np.array(bout_kind or [0], dtype=np.uint8)},
             "pads": np.array(padl, dtype=np.int32), "check": set(check_cfgs)}
        from concurrent.futures import ThreadPoolExecutor
        print(f"  kernel stage: {len(todo)} configs to run, {len(cfgs) - len(todo)} from {kdir}", flush=True)

        K["pad_names"] = list(st0.out_names)

        def one(c):
            r = kernel_config(K, c)
            tmp = kdir / f"c{c:02d}.tmp"
            tmp.write_bytes(pickle.dumps({"key": [kbase, shas[c]], "r": r}))
            tmp.replace(kdir / f"c{c:02d}.pkl")
            return r
        with ThreadPoolExecutor(max_workers=max(1, jobs)) as ex:
            for r in ex.map(one, todo):
                print(f"  kernel FF{r['c']:02d} ({r['s']} s)", flush=True)
                done[r["c"]] = r
    KR = [done[c] for c in cfgs]
    print(f"  kernel stage done ({time.time() - t0:.0f} s)", flush=True)

    # ---- cross-check of the mux output nets: gates against the model, on check_cfgs
    check = {}
    for r in KR:
        if r.get("muxgold") is None:
            continue
        c = r["c"]
        sels, _o, luts = stimuli.config_setup(ff, data, c)
        vecs = stimuli.config_vectors(ff, data, c, sels)
        want = {}
        cn = [ff.canon(t, ff.MT(t)[o].net) for t, o in chk_mux]

        def trace(k, pre, post, want=want, cn=cn):
            want[(k, 0)] = [pre[n] for n in cn]
            want[(k, 1)] = [post[n] for n in cn]
        fabric.seq_expected(ff, sels, None, vecs, luts, partial=True, trace=trace)
        gm = r["muxgold"]
        badm, cmp_n = set(), 0
        for (k, ph), vals in want.items():
            row = gm[2 * k + ph]
            for j, (h, l) in enumerate(vals):
                if h and l:
                    continue
                cmp_n += 1
                if row[j] != (1 if h else 0):
                    badm.add(j)
        check[f"FF{c:02d}"] = {"muxes": len(chk_mux), "values_compared": cmp_n, "muxes_differing": len(badm),
                               "examples": [f"{ff.tn(chk_mux[j][0])}/{chk_mux[j][1]}" for j in sorted(badm)[:10]]}
        r["muxgold"] = None
    if check:
        print(f"  mux output nets, gates against the model: {check}", flush=True)

    # ---- table (ii): per (tile, mux, code)
    rf, br = getattr(ff, "rf_pins", {}), getattr(ff, "bram_pins", {})
    pinned = {}
    for t, p in rf.items():
        for n in p["W"][2:] + p["A"][2:] + p["B"][2:]:
            pinned[n] = "constant (RegFile address bit 2..4)"
        for n in p["W"][:2] + p["A"][:2] + p["B"][:2]:
            pinned[n] = "pad or helper LUT (RegFile address bit 0 / 1)"
        for n in p["D"]:
            pinned[n] = "pad (RegFile data)"
        pinned[p["en"]] = "constant 1 (RegFile W_en)"
    for k, p in br.items():
        for key2 in ("wr_addr", "rd_addr"):
            for j, n in enumerate(p[key2]):
                pinned[n] = "pad or helper LUT (BlockRAM address bit 0)" if j == 0 else "constant (BlockRAM address bit 1..7)"
        for n in p["wr_data"]:
            pinned[n] = "pad (BlockRAM write data)"
        for n in p["C"]:
            pinned[n] = "constant (BlockRAM C bit)"
    nm_ = len(muxl)
    agg = {}
    for j, (t, o) in enumerate(muxl):
        m = ff.MT(t)[o]
        agg[j] = {k: {"sel": 0, "tog": 0, "obs_r": 0, "obs_b": 0, "item": 0, "x": 0, "nv": 0, "shown": set()}
                  for k in range(m.fan_in if m.model != "direct" else 1)}
    for r in M:
        c = r["c"]
        for j in range(nm_):
            e = agg[j].get(r["codes"][j])
            if e is None:
                continue
            e["sel"] |= 1 << c
            if r["tog"][j]:
                e["tog"] |= 1 << c
            if r["obs_r"][j]:
                e["obs_r"] |= 1 << c
            if r["obs_b"][j]:
                e["obs_b"] |= 1 << c
            e["x"] += r["x"][j]
            e["nv"] += r["nv"]
            it = r["items"].get(j)
            if it:
                e["item"] |= 1 << c
                e["shown"].update(it)
    mux_tab, open_items = [], []
    n_other = sum(len(ff.MT(t)) for t in other)
    for j, (t, o) in enumerate(muxl):
        m = ff.MT(t)[o]
        typ = ff.types[t]
        n = ff.canon(t, m.net)
        codes = []
        for k, e in agg[j].items():
            s = m.inputs[k]
            forb = bool(g.forbidden((t, o), k))
            univ = sorted(map(str, fabric.work_items_m(m, k))) if (t, o) in reach and not forb else []
            opn = [x for x in univ if x not in e["shown"]]
            codes.append({"k": k, "src": s.net if s.kind != "const" else s.port, "kind": s.kind, "const": s.kind == "const",
                          "forbidden": forb, "sel": f"{e['sel']:x}", "n_sel": bin(e["sel"]).count("1"),
                          "tog": f"{e['tog']:x}", "n_tog": bin(e["tog"]).count("1"),
                          "obs_router": f"{e['obs_r']:x}", "n_obs_router": bin(e["obs_r"]).count("1"),
                          "obs_bel": f"{e['obs_b']:x}", "n_obs_bel": bin(e["obs_b"]).count("1"),
                          "item": f"{e['item']:x}", "n_item": bin(e["item"]).count("1"),
                          "x_share": round(e["x"] / e["nv"], 4) if e["nv"] else None,
                          "n_items": len(univ), "open": opn})
            if opn and j < n_other:
                open_items.append({"tile": ff.tn(t), "type": typ, "mux": o, "family": family(typ, o, m), "code": k,
                                   "src": codes[-1]["src"], "open": opn, "n_sel": codes[-1]["n_sel"],
                                   "n_tog": codes[-1]["n_tog"], "n_obs_router": codes[-1]["n_obs_router"]})
        mux_tab.append({"tile": ff.tn(t), "type": typ, "mux": o, "family": family(typ, o, m), "sink": m.sink,
                        "model": m.model, "fan_in": m.fan_in, "bel_input": m.sink == "bel_input",
                        "reachable": (t, o) in reach, "pinned": pinned.get(n, ""), "in_netlist": (t, o) in S.out,
                        "non_lut": j < n_other, "codes": codes})

    # ---- table (i): per fault
    untest = {}
    for rr in [run] + list(also or []):
        f_ = rr / "faultsim" / "untestable.csv"
        if f_.exists():
            with f_.open() as fh:
                for u in csv.DictReader(fh):
                    untest[u["id"]] = u["sat"]
    kr = {r["c"]: r for r in KR}
    mr = {r["c"]: r for r in M}
    ftab = []
    for j, f in enumerate(F):
        loc = f["loc"]
        i = loc["mux"]
        row = f["row"]
        rec = {"id": f["id"], "path": f["path"], "polarity": f["pol"], "pos": loc["pos"],
               "census_class": row.get("class", ""), "sample": row.get("sample", "")}
        if i is not None:
            t, o = i
            m = ff.MT(t)[o]
            typ = ff.types[t]
            rec.update(tile=ff.tn(t), type=typ, mux=o, family=family(typ, o, m), bel_input=m.sink == "bel_input",
                       reachable=i in reach)
            inv = False
            if loc["pos"] == "tree":
                got = {k: S.passes(i, k, f["bit"]) for k in range(m.fan_in)}
                ks = [k for k, v in got.items() if v in ("F", ("not", "F"))]
                inv = any(got[k] == ("not", "F") for k in ks)
            else:
                ks = list(range(m.fan_in))
            # the value the fault puts on the mux output where it passes (None: not a data fault)
            rec["out_stuck"] = None if loc["pos"] not in ("tree", "out", "wire") else (1 - f["pol"]) if inv else f["pol"]
            rec["codes"] = ks if loc["pos"] in ("tree",) else "all"
        else:
            typ = ""
            ks = []
            rec.update(tile="", type="", mux="", family="source net", bel_input=False, reachable=False, codes=[])
            rs = loc.get("readers", [])
            rec["readers"] = [[ff.tn(a[0]), a[1], k] for a, k in rs[:12]]
        rec["part"] = row.get("tile_group") or group_of(typ) or pipeline.part_of(spec, f["path"])
        nm = f["name"]
        rec["name_mux"] = [ff.tn(nm[0]), nm[1], nm[2]] if nm else None
        rec["name_agrees"] = None if nm is None or i is None else             ((nm[0], nm[1]) == i or (nm[2] == "input" and any(a == (nm[0], nm[1]) for a, _k in S.leg_readers.get(f["bit"], ()))))
        rec["pack_near"] = [[ff.tn(a), b] for a, b in f["pack"][:8]]
        rec["pack_has_mux"] = None if i is None else i in f["pack"]
        rec["untestable_sat"] = untest.get(f["id"], "")
        sel_s, act_s, own_s, pin_s, mem_s, bo_s, pad_s, obr_s, obb_s, it_s, st_s = ([] for _ in range(11))
        kset = set(ks)
        pany_s = []
        furthest = 0
        outcomes = []
        any_sel = any_act = any_obs = any_obs_r = False
        memx = False
        for c in cfgs:
            K_, M_ = kr[c], mr[c]
            if i is not None:
                code = M_["codes"][pos[i]]
                sel = code in kset
                obr, obb = bool(M_["obs_r"][pos[i]]), bool(M_["obs_b"][pos[i]])
                item = pos[i] in M_["items"]
            else:
                rsel = [a for a, k in loc.get("readers", []) if a in pos and M_["codes"][pos[a]] == k]
                sel = bool(rsel)
                obr = any(M_["obs_r"][pos[a]] for a in rsel)
                obb = any(M_["obs_b"][pos[a]] for a in rsel)
                item = any(pos[a] in M_["items"] for a in rsel)
            act = bool(K_["act"][j])
            own = bool(K_["own"][j])
            pn, mm, bd = int(K_["pin"][j]), int(K_["mem"][j]), int(K_["bod"][j])
            bx, pd, px = bool(K_["box"][j]), bool(K_["padd"][j]), bool(K_["padx"][j])
            stage = 0
            if sel:
                stage = 1
                if act:
                    stage = 2
                    if own or (i is None) or loc["pos"] in ("wire", "after", "bel"):
                        stage = 3
                    if pn:
                        stage = 4
                    if mm:
                        stage = 5
                    if bx:
                        stage = 6
                    if bd:
                        stage = 7
                    if px:
                        stage = 8
                    if pd:
                        stage = 9
            if K_["dead"][j]:
                stage = min(stage, 2)
            furthest = max(furthest, stage)
            any_sel |= sel
            any_act |= sel and act
            if sel and act:
                any_obs_r |= obr
                if obb:
                    any_obs = True
                    memk = (pn | mm) & (KIND_BIT["RegFile"] | KIND_BIT["BRAM"])
                    if stage in (8, 9):
                        oc = "xpad"
                        memx |= bool(memk) and bx
                    elif stage == 6:
                        oc = "xbo"
                        memx |= bool(memk)
                    elif stage == 7:
                        oc = "lost after the block"
                    elif stage in (4, 5) and memk:
                        oc = "memory"
                    elif stage in (4, 5):
                        oc = "masked in the block"
                    else:
                        oc = "before any block"
                    outcomes.append(oc)
            sel_s.append("1" if sel else "0")
            act_s.append("1" if act else "0")
            own_s.append("1" if own else "0")
            pin_s.append(f"{pn:x}")
            mem_s.append(f"{mm:x}")
            bo_s.append("D" if bd else "X" if bx else "=")
            pad_s.append("D" if pd else "X" if px else "T" if K_["dead"][j] else "=")
            pany_s.append("1" if K_["padany"][j] else "0")
            obr_s.append("1" if obr else "0")
            obb_s.append("1" if obb else "0")
            it_s.append("1" if item else "0")
            st_s.append(str(stage))
        oc = Counter(outcomes)
        if not any_sel:
            cls = "N"
        elif not any_act:
            cls = "C"
        elif not any_obs:
            cls = "U"
        elif all(x in ("xpad", "xbo") for x in outcomes):
            cls = "X"
        elif all(x in ("xpad", "xbo", "memory") for x in outcomes):
            cls = "M"
        else:
            cls = "V"
        fam = rec["family"]
        flags = []
        if cls == "X" and memx:
            flags.append("xmem")
        if fam == "W_en" and rec.get("out_stuck") == 0:
            flags.append("xonly")   # write enable held at 0: nothing is written, every read stays X
        if fam.endswith("clr"):
            flags.append("clr")
        if any_act and not any_obs_r:
            flags.append("route_u")
        if loc["pos"] in ("bel", "src", "none"):
            flags.append("bel_logic")
        if loc["pos"] == "sel" and any_act and "1" not in own_s:
            flags.append("sibling")   # a select fault whose two legs never differ (Renovell: needs sibling values)
        if "1" in pany_s:
            flags.append("pad_unsampled")   # a pad differs at some step, but at no sample of the stimulus
        rec["pad_any"] = "".join(pany_s)
        rec.update({"class": cls, "flags": flags, "furthest": furthest, "furthest_name": STAGES[furthest],
                    "outcomes": dict(oc), "n_sel": sel_s.count("1"),
                    "n_act": sum(1 for a, b in zip(sel_s, act_s) if a == "1" and b == "1"),
                    "sel": "".join(sel_s), "act": "".join(act_s), "own": "".join(own_s), "pin": "".join(pin_s),
                    "mem": "".join(mem_s), "bo": "".join(bo_s), "pad": "".join(pad_s), "obs_router": "".join(obr_s),
                    "obs_bel": "".join(obb_s), "item": "".join(it_s), "stage": "".join(st_s)})
        ftab.append(rec)

    res = {"meta": {"run": run.name, "work": str(work), "configs": ncfg, "faults": nf, "miss_file": str(miss) if miss else None,
                    "seconds": round(time.time() - t0), "stages": list(STAGES),
                    "kind_bits": KIND_BIT, "vectors": ff.NS},
           "netlist": {"real_muxes": n_real, "found": len(S.out), "failed": {f"{ff.tn(t)}/{o}": w for (t, o), w in list(S.fail.items())[:50]},
                       "n_failed": len(S.fail), "cross_check": dict(xstat), "gates_vs_model": check,
                       "block_pins": len(pins), "block_outputs": len(bouts), "block_outputs_model": n_belout,
                       "memory_bits": len(mems)},
           "kernel": {f"FF{r['c']:02d}": {"bout_x": round(r["bout_x"], 4), "pad_x": round(r["pad_x"], 4),
                                          "rect_bout": r["rect_bout"], "rect_pad": r["rect_pad"], "samples": r["samples"],
                                          "timeouts": int(r["dead"].sum()), "pad_D": int(r["padd"].sum())} for r in KR},
           "faults": ftab, "muxes": mux_tab, "open_items": open_items}
    res["per_config"] = first_detections([run] + list(also or []), spec,
                                         {t for t in spec.types if t not in ("LUT4AB", "W_IO")} |
                                         {m["module"] for m in spec.d["top"]["macros"]})
    res["tables"] = tables(res)
    return res


# ---------------------------------------------------------------- tables and report

def tables(res: dict) -> dict:
    F = res["faults"]
    by_cls = Counter(f["class"] for f in F)
    cpf = defaultdict(Counter)
    for f in F:
        cpf[(f["part"], f["family"])][f["class"]] += 1
    cp = defaultdict(Counter)
    for f in F:
        cp[f["part"]][f["class"]] += 1
    stage = defaultdict(Counter)
    for f in F:
        stage[f["part"]][f["furthest"]] += 1
    flags = Counter(x for f in F for x in f["flags"])
    pos = Counter(f["pos"] for f in F)
    stage_cls = defaultdict(Counter)
    for f in F:
        stage_cls[f["class"]][f["furthest"]] += 1
    flag_cls = defaultdict(Counter)
    for f in F:
        for x in f["flags"]:
            flag_cls[x][f["class"]] += 1

    def n(pred):
        return sum(1 for f in F if pred(f))
    adr = ("A_ADR", "B_ADR", "W_ADR", "jump")
    xm = lambda f: f["class"] == "X" and "xmem" in f["flags"]  # noqa: E731
    go = {
        "a (RegFile, C or M on address / jump muxes, need >= 50)": {
            "count": n(lambda f: f["part"] == "RegFile" and f["class"] in "CM" and f["family"] in adr),
            "with X read of an unwritten word": n(lambda f: f["part"] == "RegFile" and f["family"] in adr and (f["class"] in "CM" or xm(f))),
            "need": 50},
        "b (RAM_IO class 2, C or M, need >= 30)": {
            "count": n(lambda f: f["part"] == "RAM_IO" and f["census_class"] == "2" and f["class"] in "CM"),
            "with X read of an unwritten word": n(lambda f: f["part"] == "RAM_IO" and f["census_class"] == "2" and (f["class"] in "CM" or xm(f))),
            "need": 30},
        "DSP (X or U, need >= 40)": {"count": n(lambda f: f["part"] == "DSP" and f["class"] in "XU"), "need": 40},
        "novelpin (N, need >= 40)": {"count": n(lambda f: f["class"] == "N"), "need": 40},
    }
    for v in go.values():
        v["go"] = v["count"] >= v["need"]
        if "with X read of an unwritten word" in v:
            v["go_with_xmem"] = v["with X read of an unwritten word"] >= v["need"]
    stop = n(lambda f: f["class"] == "V" or "xonly" in f["flags"] or "clr" in f["flags"] or f.get("untestable_sat") == "U")
    go["stop (V, X-only by construction, proven untestable or clr >= 60%)"] = {
        "count": stop, "of": len(F), "share": round(stop / max(len(F), 1), 4), "need": 0.6,
        "stop": stop >= 0.6 * len(F),
        "V": by_cls["V"], "xonly": flags["xonly"], "clr": flags["clr"],
        "untestable": n(lambda f: f.get("untestable_sat") == "U"),
        "untestable_known_for": n(lambda f: f.get("untestable_sat") != "")}
    name = Counter()
    for f in F:
        name["no mux named in the path" if f["name_mux"] is None else
             "name = structure" if f["name_agrees"] else "name differs from structure" if f["name_agrees"] is False
             else "named, no structural mux"] += 1
    packc = Counter("pack lists the mux" if f["pack_has_mux"] else "pack lists others only" if f["pack_near"]
                    else "pack finds no mux" for f in F)
    return {"classes": {c: by_cls[c] for c in CLASSES}, "sum": sum(by_cls.values()),
            "class_by_part": {p: {c: v[c] for c in CLASSES} for p, v in sorted(cp.items())},
            "class_by_part_family": {f"{p} / {fm}": {c: v[c] for c in CLASSES} for (p, fm), v in sorted(cpf.items())},
            "furthest_stage_by_part": {p: {STAGES[k]: v[k] for k in range(len(STAGES)) if v[k]} for p, v in sorted(stage.items())},
            "furthest_stage_by_class": {c: {STAGES[k]: stage_cls[c][k] for k in range(len(STAGES)) if stage_cls[c][k]}
                                        for c in CLASSES},
            "flags_by_class": {x: {c: v[c] for c in CLASSES if v[c]} for x, v in sorted(flag_cls.items())},
            "flags": dict(flags), "positions": dict(pos), "go": go, "name_mapping": dict(name), "pack_mapping": dict(packc),
            "outcomes_per_class": {c: dict(sum((Counter(f["outcomes"]) for f in F if f["class"] == c), Counter())) for c in CLASSES}}


def _tab(head: list, rows: list) -> list[str]:
    L = ["| " + " | ".join(head) + " |", "|" + "|".join("---" for _ in head) + "|"]
    L += ["| " + " | ".join(str(x) for x in r) + " |" for r in rows]
    return L


def report(res: dict) -> str:
    T, meta, nlx = res["tables"], res["meta"], res["netlist"]
    L = [f"# Switch-matrix census of {meta['run']} ({meta['configs']} configs, {meta['faults']} missed faults)", "",
         "Made by scripts/smcensus.py (see its docstring for the sources of every counter).", "",
         "Sources: selection from the model's codes and the gate-level mux tree; activation, mux output, block "
         "pin, memory word, block output and pad differences from the fault-simulation kernel (fsim.c through "
         "ctypes, unchanged) with those nets as observed outputs, sampled before and after the clock of every "
         "vector; toggling, X share, structural observation and router items from the model.", "",
         "Limits: a difference is a definite 0 / 1 mismatch where the fault-free machine is defined, so an effect "
         "that lands only in a word or pin the fault-free machine leaves X is not counted as a difference (it shows "
         "as 'block pin differs' at most). 'X' at block outputs and pads is a lower bound (one rectangle of outputs "
         "x samples per config on which the fault-free machine is defined; coverage below). Structural observation "
         "is reachability in the config's dependency graph, not sensitisation.", "",
         "## Classes", "",
         "N never selected, C selected but constant, U activated but never structurally observed (BEL view), "
         "X observed but X at a block output or pad in every such config, M memory-frozen, V visible and defined "
         "yet undetected. First class that applies.", ""]
    L += _tab(["part"] + list(CLASSES) + ["sum"],
              [[p] + [v[c] for c in CLASSES] + [sum(v.values())] for p, v in T["class_by_part"].items()] +
              [["all"] + [T["classes"][c] for c in CLASSES] + [T["sum"]]])
    L += ["", f"Sub-flags: {T['flags']}", "", "## Class by part and mux family", ""]
    L += _tab(["part / family"] + list(CLASSES) + ["sum"],
              [[k] + [v[c] for c in CLASSES] + [sum(v.values())] for k, v in T["class_by_part_family"].items()])
    L += ["", "## Stage where the faults die (the furthest stage any config reaches)", ""]
    parts = list(T["furthest_stage_by_part"])
    L += _tab(["furthest stage"] + parts + ["all"],
              [[s] + [T["furthest_stage_by_part"][p].get(s, 0) for p in parts] +
               [sum(T["furthest_stage_by_part"][p].get(s, 0) for p in parts)] for s in meta["stages"]])
    L += ["", "The same by class:", ""]
    L += _tab(["furthest stage"] + list(CLASSES),
              [[s] + [T["furthest_stage_by_class"][c].get(s, 0) for c in CLASSES] for s in meta["stages"]])
    L += ["", "Per class, what the configs that select, activate and structurally observe the fault show "
          "(counts of (fault, config)):"]
    for c in CLASSES:
        if T["outcomes_per_class"][c]:
            L.append(f"- {c}: {T['outcomes_per_class'][c]}")
    L += ["", "Sub-flags by class:"]
    for x, v in T["flags_by_class"].items():
        L.append(f"- {x}: {v}")
    L += ["", "## Go rules", ""]
    rows = []
    for k, v in T["go"].items():
        if "stop" in v:
            rows.append([k, f"{v['count']} of {v['of']} ({100 * v['share']:.1f}%)", "60%", "STOP" if v["stop"] else "no stop",
                         f"V {v['V']}, xonly {v['xonly']}, clr {v['clr']}, proven untestable {v['untestable']} "
                         f"(SAT result known for {v['untestable_known_for']})"])
        else:
            extra = ""
            if "with X read of an unwritten word" in v:
                extra = (f"with class X whose X comes out of the memory the effect reached (xmem): "
                         f"{v['with X read of an unwritten word']} ({'go' if v['go_with_xmem'] else 'no go'})")
            rows.append([k, v["count"], v["need"], "go" if v["go"] else "no go", extra])
    L += _tab(["rule", "count", "need", "verdict", "note"], rows)
    L += ["", "## Mapping of the faults to muxes", "",
          f"- position of the fault net: {T['positions']}",
          f"- name in the path against the structural mux: {T['name_mapping']}",
          f"- pack.mux_nets / nearest_muxes: {T['pack_mapping']}",
          f"- muxes found in the netlist: {nlx['found']} of {nlx['real_muxes']} ({nlx['n_failed']} failed); "
          f"cross-check {nlx['cross_check']}",
          f"- mux output nets, gates against the model: {nlx['gates_vs_model']}",
          f"- kernel outputs: {nlx['block_pins']} block pins, {nlx['memory_bits']} memory bits, "
          f"{nlx['block_outputs']} of {nlx['block_outputs_model']} block outputs", ""]
    ks = res["kernel"]
    if ks:
        n = len(ks)
        L += ["## Fault-free X and the X rectangles", "",
              f"- fault-free X at the block outputs: mean {sum(v['bout_x'] for v in ks.values()) / n:.3f} of the (output, step) cells; "
              f"at the pads: {sum(v['pad_x'] for v in ks.values()) / n:.3f}",
              f"- share of the defined cells the X rectangle covers: block outputs mean {sum(v['rect_bout'] for v in ks.values()) / n:.3f} "
              f"(min {min(v['rect_bout'] for v in ks.values()):.3f}), pads mean {sum(v['rect_pad'] for v in ks.values()) / n:.3f} "
              f"(min {min(v['rect_pad'] for v in ks.values()):.3f})",
              f"- kernel timeouts (fault, config): {sum(v['timeouts'] for v in ks.values())}; "
              f"pad D of a missed fault (must be 0): {sum(v['pad_D'] for v in ks.values())}", ""]
    # table (ii) summary
    mt = [m for m in res["muxes"] if m["non_lut"] and m["model"] != "direct"]
    fam = defaultdict(lambda: Counter())
    for m in mt:
        k = (group_of(m["type"]), m["family"])
        for c in m["codes"]:
            if c["forbidden"]:
                fam[k]["forbidden"] += 1
                continue
            fam[k]["codes"] += 1
            fam[k]["selected"] += c["n_sel"] > 0
            fam[k]["toggling"] += c["n_tog"] > 0
            fam[k]["obs_router"] += c["n_obs_router"] > 0
            fam[k]["obs_bel"] += c["n_obs_bel"] > 0
            fam[k]["item"] += c["n_item"] > 0
            fam[k]["const"] += c["const"]
            fam[k]["x"] += (c["x_share"] or 0) * c["n_sel"]
            fam[k]["selcfg"] += c["n_sel"]
        fam[k]["muxes"] += 1
        fam[k]["one_code"] += sum(1 for c in m["codes"] if c["n_sel"] > 0) == 1
        fam[k]["reachable"] += m["reachable"]
        fam[k]["pinned"] += bool(m["pinned"])
    L += ["## (tile, mux, code) of the non-LUT tiles", "",
          "Codes with a known source (forbidden: an unknown source, never selected). selected / toggling / observed / "
          "item: in at least one config. X: mean share of vectors with X at the output over the selecting configs. "
          "reachable: in Graph.reachable() (a router target); pinned: a pin the backbone sets (constant, pad or "
          "helper LUT); one code: muxes that hold the same code in every config. The per-code rows with the config "
          "masks are in smcensus.json (muxes).", ""]
    L += _tab(["part / family", "muxes", "reachable", "pinned", "one code", "codes", "const", "selected", "toggling",
               "obs router", "obs BEL", "item", "X", "forbidden"],
              [[f"{p} / {f}", v["muxes"], v["reachable"], v["pinned"], v["one_code"], v["codes"], v["const"], v["selected"], v["toggling"],
                v["obs_router"], v["obs_bel"], v["item"], f"{v['x'] / v['selcfg']:.3f}" if v["selcfg"] else "-", v["forbidden"]]
               for (p, f), v in sorted(fam.items())])
    oi = res["open_items"]
    oc = Counter()
    for e in oi:
        oc[(group_of(e["type"]), e["family"])] += len(e["open"])
    L += ["", "## Router items of the non-LUT tiles still open", "",
          f"{sum(len(e['open']) for e in oi)} items on {len(oi)} (tile, mux, code); universe as route_all "
          "(muxes in Graph.reachable(), codes with a known source). BEL-input muxes are not in the universe.", ""]
    L += _tab(["part / family", "open items"], [[f"{p} / {f}", v] for (p, f), v in sorted(oc.items())])
    L += ["", "## Per config: faults first detected by it", ""]
    for rn, v in res["per_config"].items():
        cols = list(v["first"])
        L += [f"{rn}: drop mode {v['drop']}, {v['rows']} sampled faults, curve.json equal: {v['curve_equal']}. "
              + ("Only the first detecting config is known in drop mode: 'only detected by this config' is known for the "
                 f"last config alone ({v['only']}); for the others the first-detection count is an upper bound."
                 if v["drop"] else "")]
        L += _tab(["config", "first", "first, non-LUT parts"],
                  [[c, v["first"][c], v["first_non_lut"][c]] for c in cols])
        L.append("")
    return "\n".join(L) + "\n"


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    work = run = out = miss = None
    also, jobs, ncfg, maxf, reuse = [], 4, None, None, True
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--work":
            work = Path(args[i + 1]); i += 2
        elif a == "--run":
            run = args[i + 1]; i += 2
        elif a == "--also-run":
            also.append(args[i + 1]); i += 2
        elif a == "--out":
            out = Path(args[i + 1]); i += 2
        elif a == "--miss":
            miss = Path(args[i + 1]); i += 2
        elif a == "--jobs":
            jobs = int(args[i + 1]); i += 2
        elif a == "--configs":
            ncfg = int(args[i + 1]); i += 2
        elif a == "--max-faults":
            maxf = int(args[i + 1]); i += 2
        elif a == "--fresh":
            reuse = False; i += 1
        else:
            print(__doc__)
            return 2
    if work is None or run is None or out is None:
        print(__doc__)
        return 2
    from fabtest.paths import RESULTS

    def rp(r):
        p = Path(r)
        return p if (p / "configs.json").exists() else RESULTS / work.name / r
    res = census(work, rp(run), out, miss, [rp(r) for r in also], jobs, ncfg, maxf, reuse=reuse)
    (out / "smcensus.json").write_text(json.dumps(res, indent=0) + "\n")
    (out / "SMCENSUS.md").write_text(report(res))
    T = res["tables"]
    print(f"smcensus: classes {T['classes']} (sum {T['sum']} of {res['meta']['faults']}) -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
