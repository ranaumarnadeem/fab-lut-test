#!/usr/bin/env python3
"""Test config router on the fabric graph (fabric.Array, e.g. FullFabric / GenericFabric).

A target is (tile, mux, code) with its model-level items (fabric.work_items_m);
observation only at the fabric border, stimulus only at the border inputs. Per config:
  - the observation backbone (backbone): the LUTs of every row linked into chains that
    end at the row's W_IO pads; RegFile and BlockRAM pinned to defined values;
  - then greedy over the open targets: (tile, mux) ordered by history (PathFinder-style:
    an open code was selected but not shown in an earlier config), then open work;
    select an open code and route the mux output forward to an observed net: Dijkstra
    over free muxes of every tile, inter-tile wires and pass-throughs are fixed edges
    (cost 0), LUT I -> O 2, Ci / I1 / I2 -> Co and MUX8LUT 4; a free mux costs 1, 0.4 when
    its code on the path is open, 4 when the mux still has other open codes;
  - every edge added only if it closes no loop; free muxes filled with an open loop-free
    code (loop repair by freeing a mux on the loop);
  - exact grading of the whole fabric (fabric.grade).
Configs are added until nothing open is left or configs stop adding items.
"""
from __future__ import annotations

import heapq
import itertools
import os
import time
from collections import defaultdict

from fabtest.model import fabric  # noqa: E402
from fabtest.model import sm_configs as sc  # noqa: E402
from fabtest.patterns.config import lutmodes, pindir  # noqa: E402

M = fabric.M
# BEL edges of the LUT4AB tile (LUT I -> O / Co, MUX8LUT)
BELDEPS: dict[str, list[str]] = {}
for _x in sc.LUTS:
    BELDEPS.update(sc.lut_deps(_x))
BELDEPS.update(sc.mux8_deps(0, 0))
_ARR = None   # the array of the current Graph (tile types: fabric.Array.MT)


def _env_int(name: str, default: int) -> int:
    v = os.environ.get(name, str(default)).strip()
    try:
        return int(v or 0)
    except ValueError:
        raise SystemExit(f"fabtest: {name}={v!r}: give a number") from None
# FABTEST_BIDIR=1: bidirectional cover: besides routing the mux output forward to an
# observed net, the selected input is routed backward to a net that carries a pad-driven
# (varying) signal when it does not already (drive_input). FABTEST_BIDIR=2 also: a second
# input of the mux (rotated per config) driven by another signal, so the two take opposite
# values in some vector (select / decode faults); the selected input avoids the signals of
# the mux's other inputs; backward paths prefer open codes, as forward routes do
BIDIR = _env_int("FABTEST_BIDIR", 2)
# FABTEST_SRP=1 (fabtest route --sr-pulse): the SR of the LUT flops from a pad that is 1 in the
# first vector only (stimuli.config_vectors), routed to J_SR of every LUT4AB tile it reaches
# (wires only, a tree from the pad): the chain flops are defined from the first clock, and
# the SR muxes, the J_SR path and both reset values are tested. The reset pad rotates over
# the border inputs per config and drives no test route.
SR_PULSE = _env_int("FABTEST_SRP", 0)
# FABTEST_MEMINIT=1 (fabtest route --mem-init, with the SR pulse): the first MEM_INIT_N vectors
# count through each BlockRAM's pads (write address bit 0, even and odd data bits: the half /
# byte selects), so every half / byte of both words a config uses is written before the
# chains read it; the SR pulse comes at the last of them and clears the X the chains took
# meanwhile. A pad has one such role per config (later BlockRAMs take other pads).
MEM_INIT = _env_int("FABTEST_MEMINIT", 0)
MEM_INIT_N = 8
# fabtest route / pack --opt KEY[=VAL] (pipeline.route / pack set it per call): experiment
# options, every one off when not given; read through opt(). What the fault simulation must
# apply goes into the config's own sels as a "__" marker (as "__rst", "__ini"), never from here.
#   idx0=N    bias offset of the new configs (pipeline.route; neutral replicates: multiples of 1152)
#   cutfix=1  Cfg.route / native Router::route do not enter cut nets (constant LUT outputs, cut
#             carry nodes), as succ / reaches / path_muxes already do (REVIEW item 1.6)
#   bidirfix=1 drive_input (BIDIR 2): a path's nets after a LUT carry that LUT's signal (as
#             _ctrl roots them), and the paired, unselected input's path takes no open codes
#             (nothing observes it) (REVIEW item R5)
#   meminit=2 (with --mem-init) init length by the write width each BlockRAM got (32 / 16 / 8
#             bit: 2 / 4 / 8 vectors) and the SR pulse at the end of the longest init, one
#             vector later with the output register (C5: it holds the read of the vector
#             before); backbone reports C bits that fell back to GND and unrouted data bits
#   meminit=3 as meminit=2 with the init always MEM_INIT_N vectors (only the C5 shift of the pulse)
#   srfix=0   sr_tree routes with the route cap instead of the BlockRAM far-route cap
#             (BRAM_MAX_POP, the default): the reset tree then reaches 7-10 of the demo's 84
#             LUT4AB tiles (F4: 9-11 of 15), and the flops of the others start X
#   rffix=1   the RegFile pins are routed with BRAM_MAX_POP too (the route cap left W_en, address
#             and data pins to fill: X sources that stay in the entries), a data pin without a
#             pad gets a constant
#   rst2=V    (with the SR pulse) a second pulse at vector V ("__rst_at" a list): the SR paths are
#             tested with the chain flops defined (an SR stuck at 0 then shows, as the early
#             meminit=2 pulse no longer does)
#   rfinit=1  (with --mem-init) the pads on each RegFile's write address bits 0 / 1 count too
#             (init roles parity(j & m), m = 1 .. 7, the BlockRAM roles kept, the two bits on
#             different roles): all four words are written before the pulse, so no read after it
#             returns a word never written (X kept in a flop loop otherwise); with 8 init vectors
#             the BlockRAM init pads get three independent masks each, chosen so that no RegFile
#             has both pads on one role where possible (bram_triples)
#   rfinit=2  as rfinit=1, and the BlockRAM C bits and address constants are routed with
#             BRAM_MAX_POP (on F4 the route cap made C4 = 1 fail, so the write enable came from a
#             pad with role all 1, mostly a RegFile write address pad: 2 words only), a write
#             enable pad is not a RegFile write address pad where another pad routes
#   chainvar, chaincyc, ofill, reobs, fillonly, order, retry, rlog, loopedges, loopcap, uncap,
#             jitter, jitback, novel, novelf, novelk, fillnovel, bestof: observe.py
#   packjit=1 (with jitter): pack candidates get the jitter
#   vseed=1   per-config random vectors: "__vec" {"seed": bias} (stimuli.base_vectors)
#   vtail=K   structured tail in the last vectors, K zero / flush ("__vec" "tail"); vtail_len=N its length
#   launch=1  an item counts as shown only where the mux output depends on a flop (launched): in an
#             at-speed burst the inputs are held, so a net fed by pads alone never switches at speed
#   memq=1    (with wioreg) the RegFile and BlockRAM pins that a pad drives start at its input flop
#             (mem_src), so that addresses, data and write enables switch in an at-speed burst
#   brsel=1   half-word and byte writes of a BlockRAM: the data bits they use come from other
#             pads than the write select bits (wr_data 16 / 17); from the same pads every half /
#             byte gets the same data in every write
#   brtog=P   (with --mem-init and the SR pulse) every P-th config: a LUT flop that toggles every
#             clock flips write address bit 0 of each BlockRAM (toggle_bit0). The macro writes on
#             every clock: with the address held through a burst, the clock after a late data bit
#             writes the right word over the wrong one before it is read. The reset pad is 1 from
#             the first vector to the pulse ("__rst_hold"), so the init writes are those of the pad
#   brroll=1  the BlockRAM address bits trade places with the config: the bit that a pad (or brtog)
#             switches is another one every second config, the protocol bits follow it
#   brtogp=1  (with brtog) the toggle in the passreg configs too: their OutPass flops switch at speed
#   brc=P     every P-th config and the passreg ones: one BlockRAM C bit (rotating) from a LUT flop
#             instead of a constant; the reset pad holds it at its planned value through the init
#             writes (held_bit). It takes no input of its own: the memories need them all for their init
#   keep=1    every config is kept, also one that shows no open item (route_all): for a pass
#             that is there for a mode the items do not count, such as the EN tree in every
#             config; without it a small fabric with every item shown ends the pass at once
#   reopen=N  n-detect items (route_all, _take): an item stays open until N configs have shown
#             it (each config drives the other inputs of the mux from other routes and pads)
#   fgrade=1  grade_as_driven grades with the RegFile / BlockRAM reads evaluated from the words
#             written earlier in the config's vectors, unknown where never written (fgrade.py)
#             instead of fabric.grade (reads before their write side: always 0)
#   rfproto=1 (with --mem-init and the SR pulse) the RegFile ordered address protocol: per RegFile
#             two address bits (a pair rotating with the config) from pads on W, A and B alike,
#             the other three constants, W_en from a pad, no NAND helper LUT; right after the SR
#             pulse 7 vectors W(0), W(2^i), a W_en = 0 cycle with other data, W(0), R(2^i) with
#             W_en = 0, data by address parity (3 of the 4 bits flip). Pads have one protocol
#             role per config (rf_proto_roles), written as "__ini" values through the pulse
#   brproto=1 (with --mem-init, the SR pulse, 8 init vectors) the BlockRAM ordered address
#             protocol in the configs with 32-bit writes (C0 C1 = 0) and C4 = 1: two of the
#             address bits 1..7 (rotating) from role pads on both ports, bit 0 and the data from
#             role pads, all 8 words written in the init vectors, then the 7 vectors of
#             br_proto_roles after the pulse; the role pads are shared with rfproto's role map
#   pindir=1  (with the SR pulse) the config tests the fabric through shared pins: pindir.py
#   batch=P   (batch.py) P configs at a time in P processes, each on its own share of the open
#             codes; the result depends on P, not on timing. batchtail=N: the last N configs of the
#             pass one after another again
OPTS: dict = {}

MEM_INIT_LEN = {0: 2, 1: 4, 2: 8}   # meminit=2: init vectors by write width code (C0 C1)


def opt(key: str, default=0):
    """Route option key (OPTS, --opt), default when not given."""
    return OPTS.get(key, default)


def loop_edges_on() -> bool:
    """observe.py loopedges: on by default with the SR pulse (--sr-pulse, --mem-init), off
    without it; --opt loopedges=0 / 1 either way. Without a reset every LUT flop starts X: the
    loop-free configs of the exact check keep more covers, whose longer flop paths carry that
    X to the pads for the whole test (demo, 4 configs: 65% of the pad outputs X, 99% with it)."""
    return bool(opt("loopedges", 1 if SR_PULSE else 0))


def _uncapped() -> bool:
    """observe.py: reaches without the max_reach cap (loopedges unless loopcap, or uncap)."""
    return bool((loop_edges_on() and not opt("loopcap")) or opt("uncap"))

BACK_MAX_POP = 4000   # backward search cap (nets popped); [route] back_max_pop, scaled by tile count
BIDIR_STATS = defaultdict(int)   # drive_input: already driven / routed / failed
CBITS_PATTERN = [0x0F, 0xF0, 0x33, 0xCC, 0x55, 0xAA]   # W_IO Config_access bits per config


def MM(i):
    """Mux object of id (tile, mux name)."""
    return _ARR.MT(i[0])[i[1]]


CI_MIN_DEPTH = 4   # carry graph: a carry-mode LUT's Ci at least this many majority stages from an X


class Graph:
    """Routing graph of an array. carry (fabtest pack): the I0 mux of every LUT as two nodes,
    I0 -> I0a -> O and Ci -> I0b -> O, and a config cuts one of them (backbone: I0b, or I0a
    for its carry-mode LUTs). ensr (fabtest pack): EN / SR -> O (the flop), so a target on an
    EN / SR mux is observed through the LUT output. The default graph has neither."""

    def __init__(self, arr: fabric.Array, carry: bool = False, ensr: bool = False, dsppass=None):
        global _ARR
        _ARR = self.arr = arr
        if hasattr(arr, "io_tiles"):   # --opt wioreg: W_IO A_Q / B_Q selectable (fabric.Array.wq)
            arr.wq = bool(int(opt("wioreg")))
        self.dsppass = bool(int(opt("dsppass"))) if dsppass is None else dsppass
        self.kinds = {"carry": carry, "ensr": ensr}   # lutmodes.graph_for: the same graph without dsppass
        cn = arr.canon
        self.ids = [(t, o) for t in arr.tiles for o in arr.MT(t)]
        self.real = [(t, o) for t, o in self.ids if MM((t, o)).model != "direct"]
        self.net_of = {(t, o): cn(t, MM((t, o)).net) for t, o in self.ids}
        self.mux_of = {n: i for i, n in self.net_of.items()}
        self.pos = {i: k for k, i in enumerate(self.ids)}
        self.max_pop = getattr(arr, "route_max_pop", None)
        self.max_reach = getattr(arr, "route_max_reach", None)
        self.readers: dict[str, list] = defaultdict(list)
        for t, o in self.real:
            for k, s in enumerate(MM((t, o)).inputs):
                if s.kind != "const" and not self.forbidden((t, o), k):
                    self.readers[cn(t, s.net)].append(((t, o), k))
        self.fixed: dict[str, list] = defaultdict(list)
        self.fixed_pred: dict[str, list] = defaultdict(list)

        def edge(a, b, c):
            self.fixed[a].append((b, c))
            self.fixed_pred[b].append(a)
        direct = max(0.0, float(opt("wioreg")) - 1) if getattr(arr, "wq", False) else 0.0
        for t in arr.io_tiles:   # W_IO BELs: pad in -> A_O, A_I / A_T -> pad out
            for p in "AB":
                edge(cn(t, f"{p}_O_top"), cn(t, f"{p}_O"), direct)
                if getattr(arr, "wq", False):   # the registered pad input, one edge later
                    edge(cn(t, f"{p}_O_top"), cn(t, f"{p}_Q"), 0.0)
                edge(cn(t, f"{p}_I"), cn(t, f"{p}_I_top"), 0.0)
                edge(cn(t, f"{p}_T"), cn(t, f"{p}_T_top"), 0.0)
        for t in getattr(arr, "other_tiles", []):   # full fabric: other tile types
            gt = arr.generic(t)
            for o, m in gt.muxes.items():
                if m.model == "direct" and m.inputs[0].kind != "const":
                    edge(cn(t, m.inputs[0].net), cn(t, m.net), 0.0)
            for o, i in gt.passes.items():
                edge(cn(t, i), cn(t, o), 0.0)
            if self.dsppass:   # --opt dsppass: MULADD C bit k -> Q bit k (Q = A * B + C at config
                for o, (op, a) in sorted(arr.bel_ops(t).items()):   # 0: a C bit flips its Q bit)
                    if op == "M":
                        edge(a[0][16 + a[1]], cn(t, o), 4.0)
        self.ci_nodes: dict = {}
        for t in arr.lut_tiles:
            for o, m in M.items():
                if m.model == "direct":
                    edge(cn(t, m.inputs[0].net), cn(t, m.net), 0.0)
            for o, i in sc.PASS.items():
                edge(cn(t, i), cn(t, o), 0.0)
            for out, ins in BELDEPS.items():
                for i in ins:
                    if carry and out.endswith("_O") and i.endswith("_I0"):
                        continue   # through I0a below
                    edge(cn(t, i), cn(t, out), 2.0 if out.endswith("_O") else 4.0)
            for x in sc.LUTS if carry or ensr else ():
                o = cn(t, f"L{x}_O")
                if carry:
                    a, b = cn(t, f"L{x}_I0a"), cn(t, f"L{x}_I0b")
                    edge(cn(t, f"L{x}_I0"), a, 0.0)
                    edge(cn(t, f"L{x}_Ci"), b, 0.0)
                    edge(a, o, 2.0)
                    edge(b, o, 2.0)
                    self.ci_nodes[(t, x)] = (a, b)
                if ensr:
                    for p in ("EN", "SR"):
                        edge(cn(t, f"L{x}_{p}"), o, 2.0)
        self.out_nets = set(arr.border_out)
        self.ci_prev, self.ci_ok = self._carry_chains() if carry else ({}, set())

    def _carry_chains(self) -> tuple[dict, set]:
        """Carry graph: per LUT the LUT whose Co its Ci reads (through direct muxes and
        wires), and the LUTs whose Ci is at least CI_MIN_DEPTH majority stages from the
        chain's start. A chain starts at a net that is no LUT's Co (the terminal tile at the
        column end): taken as unknown, X; a stage passes an X only when its I1 and I2
        differ, so it fades by half per stage."""
        cn = self.arr.canon
        co_of = {cn(t, f"L{x}_Co"): (t, x) for t in self.arr.lut_tiles for x in sc.LUTS}
        prev, root = {}, {}
        for t in self.arr.lut_tiles:
            for x in sc.LUTS:
                n, seen = cn(t, f"L{x}_Ci"), set()
                while n not in co_of and n not in seen:
                    seen.add(n)
                    p = self.fixed_pred.get(n, ())
                    if len(p) != 1:
                        break
                    n = p[0]
                if n in co_of:
                    prev[(t, x)] = co_of[n]
                else:
                    root[(t, x)] = n
        depth: dict = {}
        for k0 in list(prev) + list(root):
            path, k = [], k0
            while k not in depth and k in prev and k not in path:
                path.append(k)
                k = prev[k]
            if k in depth:
                d = depth[k]
            elif k in root:
                d = depth[k] = 0
            else:
                d = 99   # a carry loop: never X from outside
            for p in reversed(path):
                d = min(d + 1, 99)
                depth[p] = d
        return prev, {k for k, d in depth.items() if d >= CI_MIN_DEPTH}

    def src(self, i, k):
        t, o = i
        s = MM(i).inputs[k]
        return None if s.kind == "const" else self.arr.canon(t, s.net)

    @staticmethod
    def forbidden(i, k) -> bool:
        """Sources with an unknown value are never selected (fabric.Array.forbidden_src)."""
        return _ARR.forbidden_src(i[0], i[1], k)

    def reachable(self) -> set:
        """Mux ids whose output can reach a border output for some selection."""
        pred = defaultdict(set)
        for a, lst in self.fixed.items():
            for b, _c in lst:
                pred[b].add(a)
        for n, lst in self.readers.items():
            for i, _k in lst:
                pred[self.net_of[i]].add(n)
        seen, stack = set(self.out_nets), list(self.out_nets)
        while stack:
            n = stack.pop()
            for p in pred.get(n, ()):
                if p not in seen:
                    seen.add(p)
                    stack.append(p)
        return {i for i in self.ids if self.net_of[i] in seen}


class Sel(dict):
    """(tile, mux) -> code, in the order the router chose them. mark() and since(mark) tell what
    was added in between, at a cost that does not grow with the config (a copy of the keys per
    attempted route took a third of the routing time)."""
    __slots__ = ("_log",)

    def __init__(self, *a):
        super().__init__(*a)
        self._log: list = []   # (key, added or deleted)

    def __setitem__(self, i, k):
        if i not in self:
            self._log.append((i, True))
        dict.__setitem__(self, i, k)

    def __delitem__(self, i):
        dict.__delitem__(self, i)
        self._log.append((i, False))

    def mark(self) -> int:
        return len(self._log)

    def since(self, mark: int) -> set:
        """The keys here now that were not here at the mark."""
        first: dict = {}   # the first change after the mark tells whether the key was there
        for i, added in self._log[mark:]:
            first.setdefault(i, added)
        return {i for i, added in first.items() if added and i in self}

    def _no(self, *a, **k):
        raise NotImplementedError("cfg.sel: only [] =, del and reads")
    pop = popitem = update = setdefault = clear = __ior__ = _no


class Cfg:
    """One config under construction (pure Python; NativeCfg keeps the same state in C++).
    sel: (tile, mux) -> code, in the order the router chose them; obs: the observed nets
    (push_obs / pop_obs: a point-to-point route observes only its targets); cut: the
    constant LUT outputs (no input -> output edge)."""

    def __init__(self, g: Graph, outs=None):
        """outs: the nets the config observes (pindir.outs), None: every pad output."""
        outs = g.out_nets if outs is None else outs
        self.g = g
        self.sel = Sel()
        self.obs = set(outs)
        self.cut: set = set()
        self._obs_saved: list = []
        for n in list(outs):
            self._mark(n)

    def obs_has(self, n) -> bool:
        return n in self.obs

    def push_obs(self, targets) -> None:
        self._obs_saved.append(self.obs)
        self.obs = set(targets)

    def pop_obs(self) -> None:
        self.obs = self._obs_saved.pop()

    def set_cut(self, nets) -> None:
        self.cut = set(nets)

    def add_cut(self, n) -> None:
        self.cut.add(n)

    def del_cut(self, n) -> None:
        self.cut.discard(n)

    def _open_muxes(self, open_work: dict) -> set:
        """Muxes with open work (cached per open_work dict; it does not change during a config)."""
        if getattr(self, "_om_src", None) is not open_work:
            self._om_src = open_work
            self._om = {(t, o) for (t, o, _k), v in open_work.items() if v}
        return self._om

    def succ(self, n):
        cut = self.cut
        for t, _c in self.g.fixed.get(n, ()):
            if t not in cut:   # constant LUT outputs: no input -> output edge
                yield t
        for i, k in self.g.readers.get(n, ()):
            if self.sel.get(i) == k:
                yield self.g.net_of[i]
        loop = self.g.__dict__.get("loop")
        if loop:   # loopedges: combinational BEL ops of other tiles (loop check only)
            yield from loop.get(n, ())

    def preds(self, n):
        out = [] if n in self.cut else list(self.g.fixed_pred.get(n, ()))
        i = self.g.mux_of.get(n)
        if i is not None and i in self.sel:
            s = self.g.src(i, self.sel[i])
            if s is not None:
                out.append(s)
        return out

    def _mark(self, n):
        stack = [n]
        while stack:
            x = stack.pop()
            for p in self.preds(x):
                if p not in self.obs:
                    self.obs.add(p)
                    stack.append(p)

    def reaches(self, a, b) -> bool:
        """a reaches b (an edge b -> a would close a loop). Large models cap the search
        (fabric.route_max_reach): past it no loop is assumed; build_config's exact
        check (cycles + break_loops) catches the rest."""
        seen, stack = {a}, [a]
        cap = None if _uncapped() else self.g.max_reach   # loopedges / uncap: an exact check
        while stack:
            n = stack.pop()
            if n == b:
                return True
            if cap and len(seen) > cap:
                return False
            for t in self.succ(n):
                if t not in seen:
                    seen.add(t)
                    stack.append(t)
        return False

    def path_muxes(self, a, b) -> list:
        prev, stack = {a: None}, [a]
        while stack:
            n = stack.pop()
            if n == b:
                out = []
                while n is not None:
                    i = self.g.mux_of.get(n)
                    if i is not None and i in self.sel:
                        out.append(i)
                    n = prev[n]
                return out
            for t in self.succ(n):
                if t not in prev:
                    prev[t] = n
                    stack.append(t)
        return []


    def assign(self, i, k) -> bool:
        if i in self.sel:
            return self.sel[i] == k
        if self.g.forbidden(i, k):
            return False
        s = self.g.src(i, k)
        if s is not None and self.reaches(self.g.net_of[i], s):
            return False
        self.sel[i] = k
        if self.obs_has(self.g.net_of[i]):
            self._mark(self.g.net_of[i])
        return True

    def route(self, start, open_work, banned):
        dist, prev, pq = {start: 0.0}, {}, [(0.0, start)]
        cap = self.g.max_pop
        pops = 0
        # cutfix (and always on the T2 carry graph, lutmodes): no fixed edge into a cut net (as succ)
        cut = self.cut if opt("cutfix") or getattr(self.g, "t2_carry", False) else ()
        jit = self.__dict__.get("_jit")
        ccost = self.__dict__.get("_cc")   # observe.py novel: per (mux, code) cost
        om = self._open_muxes(open_work) if open_work else ()   # fixed during the search
        while pq:
            d, n = heapq.heappop(pq)
            if d > dist.get(n, 1e18):
                continue
            pops += 1
            if cap and pops > cap:
                return None   # large models: give up far searches (fabric.route_max_pop)
            if n != start and n in self.obs:
                self.last_end = n
                path = []
                while n != start:
                    p, step = prev[n]
                    if step:
                        path.append(step)
                    n = p
                return path[::-1]
            # wires_only (routes that carry a value: constants, addresses, data): no BEL
            # edges (cost > 0, LUT input -> output), whose output is a different signal
            cand = [(t, c, None) for t, c in self.g.fixed.get(n, ())
                    if not (getattr(self, "wires_only", False) and c > 0) and t not in cut]
            for i, k in self.g.readers.get(n, ()):
                if (i, k) in banned:
                    continue
                if i in self.sel:
                    if self.sel[i] == k:
                        cand.append((self.g.net_of[i], 0.0, None))
                else:
                    if open_work.get((*i, k)):
                        c = 0.4
                    elif i in om:
                        c = 4.0
                    else:
                        c = 1.0
                    if jit:   # observe.py jitter: a per-config cost on every free mux
                        c += jit[self.g.pos[i]]
                    if ccost:
                        c += ccost[self.g.pos[i]][k]
                    cand.append((self.g.net_of[i], c, (i, k)))
            for t, c, step in cand:
                nd = d + c
                if nd < dist.get(t, 1e18):
                    dist[t] = nd
                    prev[t] = (n, step)
                    heapq.heappush(pq, (nd, t))
        return None

    def try_cover(self, i, k, open_work) -> bool:
        ok = self._try_cover(i, k, open_work)
        if ok and BIDIR:
            s = self.g.src(i, k)
            if s is not None:
                if BIDIR >= 2:
                    _drive_pair(self, i, k, s)
                else:
                    drive_input(self, s)
        return ok

    def _try_cover(self, i, k, open_work) -> bool:
        direct = MM(i).model == "direct"
        if not direct and not self.assign(i, k):
            return False
        start = self.g.net_of[i]
        if self.obs_has(start):
            return True
        banned: set = set()
        for _ in range(6):
            path = self.route(start, open_work, banned)
            if path is None:
                break
            done = []
            for i2, k2 in path:
                if self.assign(i2, k2):
                    done.append(i2)
                else:
                    banned.add((i2, k2))
                    break
            else:
                self._mark(self.last_end)   # the only new edges are the path's: mark back from its end
                return True
            for i2 in done:
                del self.sel[i2]
        if not direct:
            del self.sel[i]
        return False


class _Sel(Sel):
    """cfg.sel of a NativeCfg: writes through to C++."""
    __slots__ = ("_r", "_pos")

    def __init__(self, r, pos):
        super().__init__()
        self._r, self._pos = r, pos

    def __setitem__(self, i, k):
        Sel.__setitem__(self, i, k)
        self._r.sel_set(self._pos[i], k)

    def __delitem__(self, i):
        Sel.__delitem__(self, i)
        self._r.sel_del(self._pos[i])


def _native_router(g: Graph):
    """The C++ Router of a Graph (built once; NativeCfg resets it per config), or None."""
    if getattr(g, "_native", False) is not False:
        return g._native
    from fabtest import native
    mod = native.load()
    g._native = None
    if mod is None:
        return None
    nets = set(g.fixed) | {b for lst in g.fixed.values() for b, _c in lst} | set(g.fixed_pred)
    nets |= set(g.readers) | set(g.net_of.values()) | set(g.out_nets)
    loop = g.__dict__.get("loop")
    if loop:   # loopedges (observe.loop_edges)
        nets |= set(loop) | {b for lst in loop.values() for b in lst}
    src = []
    for i in g.ids:
        row = [g.src(i, k) for k in range(MM(i).fan_in)]
        nets |= {s for s in row if s is not None}
        src.append(row)
    names = sorted(nets)
    nid = {n: j for j, n in enumerate(names)}
    mux_of = [-1] * len(names)
    for n, i in g.mux_of.items():
        mux_of[nid[n]] = g.pos[i]
    g._native = mod.Router(
        len(names),
        [[(nid[b], c) for b, c in g.fixed.get(n, ())] for n in names],
        [[nid[a] for a in g.fixed_pred.get(n, ())] for n in names],
        [[(g.pos[i], k) for i, k in g.readers.get(n, ())] for n in names],
        [nid[g.net_of[i]] for i in g.ids], mux_of,
        [[-1 if s is None else nid[s] for s in row] for row in src])
    g._nnames, g._nid = names, nid
    if loop:
        g._native.set_loop([[nid[b] for b in loop.get(n, ())] for n in names])
    return g._native


class NativeCfg(Cfg):
    """Cfg with its search state and searches in C++ (native/router.cpp); same results."""

    def __init__(self, g: Graph, r, outs=None):
        outs = g.out_nets if outs is None else outs
        self.g, self._r = g, r
        r.reset()
        self._nid, self._names = g._nid, g._nnames
        self.sel = _Sel(r, g.pos)
        self._open_src = None
        for n in outs:
            r.obs_add(self._nid[n])
        for n in list(outs):
            self._mark(n)

    def _id(self, n) -> int:
        return self._nid.get(n, -1)

    def obs_has(self, n) -> bool:
        return self._r.obs_has(self._id(n))

    def push_obs(self, targets) -> None:
        self._r.push_obs([j for j in map(self._id, targets) if j >= 0])

    def pop_obs(self) -> None:
        self._r.pop_obs()

    def set_cut(self, nets) -> None:
        self._r.set_cut([j for j in map(self._id, nets) if j >= 0])

    def add_cut(self, n) -> None:
        self._r.add_cut(self._id(n))

    def del_cut(self, n) -> None:
        self._r.del_cut(self._id(n))

    def _mark(self, n):
        self._r.mark(self._id(n))

    def reaches(self, a, b) -> bool:
        return self._r.reaches(self._id(a), self._id(b), 0 if _uncapped() else self.g.max_reach or 0)

    def path_muxes(self, a, b) -> list:
        return [self.g.ids[m] for m in self._r.path_muxes(self._id(a), self._id(b))]

    def route(self, start, open_work, banned):
        if open_work and self._open_src is not open_work:
            self._open_src = open_work
            pos = self.g.pos
            self._r.set_open([(pos[(t, o)], k) for (t, o, k), v in open_work.items() if v],
                             [pos[i] for i in self._open_muxes(open_work)])
        pos = self.g.pos
        res = self._r.route(self._id(start), [(pos[i], k) for i, k in banned], self.g.max_pop or 0,
                            bool(getattr(self, "wires_only", False)), bool(open_work),
                            bool(opt("cutfix") or getattr(self.g, "t2_carry", False)))
        if res is None:
            return None
        self.last_end = self._names[self._r.last_end()]
        return [(self.g.ids[m], k) for m, k in res]


def make_cfg(g: Graph, bias: int = 0) -> Cfg:
    """NativeCfg when the native module builds (FABTEST_NATIVE=0: always Python), else Cfg."""
    r = _native_router(g)
    outs = pindir.outs(g, bias)
    return Cfg(g, outs) if r is None else NativeCfg(g, r, outs)


def sels_of(g: Graph, sel: dict) -> dict:
    out = {t: {} for t in g.arr.tiles}
    for (t, o), k in sel.items():
        out[t][o] = k
    return out


TIMES: list = []   # route_all: seconds per phase of every config built (pipeline: route_times.json)
_PHASE: dict = {}  # build_config: the phases of the config being built


def _phase(name: str, t0: float) -> float:
    t = time.perf_counter()
    _PHASE[name] = _PHASE.get(name, 0.0) + t - t0
    return t


def build_config(g: Graph, open_work: dict, hist: dict, bias: int, seed=None, fill_work: dict | None = None) -> dict:
    """fill_work (batch.py): the open work the fill prefers, when open_work is only this config's share."""
    g0 = g
    tp = time.perf_counter()
    if OPTS:   # --opt carry: the carry graph in the carry configs (lutmodes)
        g = lutmodes.graph_for(g, bias)
    if g is not g0 and (opt("novel") or opt("fillnovel") or opt("order") or opt("reobs")):
        from fabtest.patterns.config import observe   # carry graph: observe.py's run state of g0
        observe.share_state(g0, g)
    cfg = make_cfg(g, bias)
    cfg.bias, cfg._open_work = bias, open_work
    if opt("jitter"):   # observe.py: route costs varied per config
        from fabtest.patterns.config import observe
        observe.set_jitter(g, cfg, bias)
    if opt("novel"):   # observe.py: novelty costs from the configs kept so far
        from fabtest.patterns.config import observe
        observe.set_novel(g, cfg)
    g0.last_seed = g.last_seed = seed(cfg, bias) if seed is not None else None
    if OPTS and seed is not None:   # --opt carrylate=2: carry setup late if early cost pin routes
        cfg, rep = lutmodes.carry_auto(cfg, g.last_seed, seed, bias)
        g0.last_seed = g.last_seed = rep
    tp = _phase("backbone", tp)

    def work(i):
        return sum(len(open_work.get((*i, k), ())) for k in range(MM(i).fan_in))
    if opt("order"):   # observe.py: hard-first (static + learned difficulty) after history
        from fabtest.patterns.config import observe
        key = lambda i: (-hist.get(i, 0), -observe.difficulty(g, i, open_work), -work(i),  # noqa: E731
                         (g.pos[i] + bias * 7) % len(g.ids))
    else:
        key = lambda i: (-hist.get(i, 0), -work(i), (g.pos[i] + bias * 7) % len(g.ids))  # noqa: E731
    order = sorted((i for i in g.ids if work(i)), key=key)
    if opt("fillonly") and bias - int(opt("idx0")) >= int(opt("fillonly")):
        order = []   # observe.py fillonly: backbone and fill only
    global BACK_MAX_POP
    retry, cap0, back0, tried, failed = int(opt("retry")), g.max_pop, BACK_MAX_POP, 0, 0
    for i in order:
        if i in cfg.sel:
            continue
        ks = sorted((k for k in range(MM(i).fan_in) if open_work.get((*i, k))),
                    key=lambda k: (-len(open_work[(*i, k)]), (k + bias) % MM(i).fan_in))
        if retry and hist.get(i, 0) >= 2:   # observe.py retry: a larger search for a target that failed twice
            g.max_pop = cap0 * retry if cap0 else cap0
            BACK_MAX_POP = back0 * retry
        try:
            for k in ks:
                tried += 1
                if cfg.try_cover(i, k, open_work):
                    break
            else:
                failed += bool(ks)
        finally:
            g.max_pop, BACK_MAX_POP = cap0, back0
    if opt("reobs"):   # observe.py: covers for the free unobserved muxes (n-detect)
        from fabtest.patterns.config import observe
        t2, g2 = observe.reobserve(g, cfg, open_work, bias)
        tried, failed = tried + t2, failed + t2 - g2
    if opt("rlog"):   # observe.py route log: the free muxes the fill gets, observed ones among them
        free = [i for i in g.real if i not in cfg.sel]
        nfree, nfree_obs = len(free), sum(1 for i in free if cfg.obs_has(g.net_of[i]))
    tp = _phase("covers", tp)
    sels = fill(g, cfg, open_work if fill_work is None else fill_work, bias)
    _phase("fill", tp)
    if opt("order") or opt("rlog") or opt("reobs"):   # observe.py: after the fill, whose codes observe more
        from fabtest.patterns.config import observe
        if opt("rlog"):
            g0.last_rlog = g.last_rlog = {**observe.route_log(g, cfg, tried, failed), "free": nfree,
                                          "free_obs": nfree_obs}   # g0: route_all logs it
        if opt("order") or opt("reobs"):
            observe.learn(g, cfg)
    if opt("novel") or opt("fillnovel"):   # observe.py: route_all counts them if it keeps the config
        from fabtest.patterns.config import observe
        g0.last_used = g.last_used = observe.used_codes(g, cfg)   # g0: route_all / best_of commit it
    return sels


FILL_TRIES, FILL_ROTATE = 20000, 5000   # fill's loop repair, scaled above the demo's size (pipeline.apply_caps)


def fill(g: Graph, cfg: Cfg, open_work: dict, bias: int) -> dict:
    """Free muxes: an open loop-free code, else any loop-free code (loop
    repair: free a mux on the loop, fill it again later). Returns selects."""
    todo = [i for i in g.real if i not in cfg.sel]
    # Decorrelation: muxes that share inputs (the LUT pairs A / B, C / D, ...
    # and their J2MID jump muxes read the same wires) would otherwise pick the
    # same source, and equal signals hide every select-bit test between them;
    # a source already selected by another mux of the tile is taken last.
    used: dict = defaultdict(set)
    for i, k in cfg.sel.items():
        used[i[0]].add(g.src(i, k))
    tries = 0
    if opt("ofill"):   # observe.py: from the observed frontier backwards
        from fabtest.patterns.config import observe
        observe.fill_loop(g, cfg, open_work, bias, todo, used)
        todo = []
    if opt("fillnovel"):   # observe.py: least often observed code first
        from fabtest.patterns.config import observe
        nov = lambda i, k: observe.code_count(g, i, k)  # noqa: E731
    else:
        nov = lambda i, k: 0  # noqa: E731
    while todo:
        i = todo.pop(0)
        fan = MM(i).fan_in
        u = used[i[0]]
        ks = sorted((k for k in range(fan) if not g.forbidden(i, k)),
                    key=lambda k: (not open_work.get((*i, k)), nov(i, k), g.src(i, k) in u, (k + bias) % fan))
        if not ks:   # every input unknown (its output is tainted): X whatever the code, left at 0
            continue
        ok = next((k for k in ks if cfg.assign(i, k)), None)   # (a failed assign changes nothing)
        if ok is not None:
            u.add(g.src(i, ok))
            continue
        tries += 1
        if tries > FILL_TRIES:
            raise SystemExit(f"{i}: loop repair did not converge")
        # the first code (rotated past FILL_ROTATE tries) whose loop has a mux that can be freed
        r0 = 0 if tries <= FILL_ROTATE else (tries // 2) % len(ks)
        for k in ks[r0:] + ks[:r0]:
            on_loop = [x for x in cfg.path_muxes(g.net_of[i], g.src(i, k)) if x != i
                       and MM(x).model != "direct" and x not in getattr(cfg, "pinned", ())]
            if on_loop:
                break
        else:
            raise SystemExit(f"{i}: every input closes a loop through fixed muxes only")
        # past that two muxes keep freeing each other (every input of one loops
        # through the other): take the other inputs and the other muxes of the loop in turn
        victim = on_loop[0] if tries <= FILL_ROTATE else on_loop[(tries // 50) % len(on_loop)]
        del cfg.sel[victim]
        if not cfg.assign(i, k):
            todo.insert(0, i)
        todo.append(victim)
    sels = sels_of(g, cfg.sel)
    for t in g.arr.io_tiles:
        sels[t]["__cbits"] = CBITS_PATTERN[bias % len(CBITS_PATTERN)]
        if getattr(g.arr, "wq", False):   # --opt wioreg: A_Q / B_Q modelled (fabric.Array.ops, op r)
            sels[t]["__wq"] = 1
    pindir.mark(cfg, sels)   # --opt pindir: which pads drive ("__pin")
    for t, c in getattr(cfg, "lut_const", {}).items():   # before the loop check: constants
        sels[t]["__lut"] = dict(c)
    for t, xs in getattr(cfg, "lut_ci", {}).items():     # carry-mode LUTs (fabtest pack)
        if xs:
            sels[t]["__ci"] = sorted(xs)
    for t, xs in getattr(cfg, "lut_comb", {}).items():   # combinational chain LUTs (lutmodes)
        if xs:
            sels[t]["__comb"] = sorted(xs)
    if OPTS:   # --opt m8: MUX8LUT modes after routing, loop-free (lutmodes)
        lutmodes.dsp_mbit(g, sels, bias)    # --opt dsppass=2: MULADDs bit by bit ("__mbit"), first
        lutmodes.m8_modes(g, sels, bias)
        lutmodes.pass_regs(g, sels, bias)   # --opt passreg: RAM_IO pass registers ("__bel")
        lutmodes.dsp_modes(g, sels, bias)   # --opt dspmode: DSP MULADD modes ("__bel")
    if getattr(cfg, "sr_tiles", None):   # SR pulse (SR_PULSE): the tiles, the reset pad
        from fabtest.model import wio_model as wm
        for t in cfg.sr_tiles:
            sels[t]["__srp"] = 1
        j = g.arr.border_in.index(cfg.sr_pad)
        rt = g.arr.io_tiles[j // len(wm.PADS_IN)]
        sels[rt]["__rst"] = wm.PADS_IN[j % len(wm.PADS_IN)]
        if getattr(cfg, "mem_init", None):   # MEM_INIT: the pulse after the BlockRAM init vectors
            late = int(bool(opt("memq")) and getattr(g.arr, "wq", False))   # memq=1: the writes one vector later
            sels[rt]["__rst_at"] = getattr(cfg, "mem_rst_at", MEM_INIT_N - 1 + late)
        if getattr(cfg, "rst_hold", False):   # brtog: the toggle flops at 0 through the init writes
            sels[rt]["__rst_hold"] = 1
        if opt("rst2") > sels[rt].get("__rst_at", 0):   # rst2=V: a second pulse at vector V
            sels[rt]["__rst_at"] = [sels[rt].get("__rst_at", 0), opt("rst2")]
    for net, bits in getattr(cfg, "mem_init", {}).items():   # MEM_INIT: the pads' init values
        t, p = pad_port(g.arr, net)
        sels[t].setdefault("__ini", {})[p] = list(bits)
    if (opt("vseed") or opt("vtail")) and getattr(g.arr, "io_tiles", None):   # the config's own vectors
        sels[g.arr.io_tiles[0]]["__vec"] = {**({"seed": bias} if opt("vseed") else {}),
                                            **({"tail": opt("vtail")} if opt("vtail") else {}),
                                            **({"len": opt("vtail_len")} if opt("vtail_len") else {})}
    if getattr(cfg, "rf_proto", None):   # rfproto=1: the protocol pads' values through the pulse
        rf_proto_ini(g.arr, cfg, sels)   # after "__vec": base_vectors reads the marker
    moves = g.arr.break_loops(sels, max_moves=getattr(g.arr, "loop_max_moves", 2000),
                              pinned=getattr(cfg, "pinned", frozenset()))
    if moves:   # break_loops finds the loops itself: no move if there is none
        print(f"    (array check: {len(moves)} loop moves)", flush=True)
    if opt("xpulse"):   # --opt xpulse: second SR pulse with the fewest X outputs (lutmodes, includes dspxfix)
        lutmodes.reg_xpulse(g.arr, sels, bias)
    elif opt("dspxfix"):   # --opt dspxfix: second SR pulse once the MULADD registers settle (lutmodes)
        lutmodes.dsp_xfix(g.arr, sels, bias)
    return sels


def _const_nets(cfg) -> set:
    """Outputs of the constant LUTs of the config (their inputs do not reach the output)."""
    return {out for v in (0, 1) for _t, out in getattr(cfg, "consts", {}).get(v, ())}


def _ctrl(cfg) -> set:
    """Nets that carry a pad-driven, varying signal in cfg: forward from the border inputs
    through wires, BEL edges (not out of a constant LUT) and selected muxes. Computed once
    per config (after the seed) and grown by drive_input."""
    c = cfg.__dict__.get("_ctrl_set")
    if c is not None:
        return c
    g = cfg.g
    const = _const_nets(cfg)
    lutcut = cfg.__dict__.get("_lutcut", ())
    c = set(stim_pads(cfg))
    root = {n: n for n in c}   # the signal a net carries: its pad, or the LUT it comes out of
    stack = list(c)
    while stack:
        n = stack.pop()
        nxt = [(b, b if cost > 0 else root[n]) for b, cost in g.fixed.get(n, ())
               if b not in const and b not in lutcut]
        nxt += [(g.net_of[i], root[n]) for i, k in g.readers.get(n, ()) if cfg.sel.get(i) == k]
        for b, r in nxt:
            if b not in c:
                c.add(b)
                root[b] = r
                stack.append(b)
    cfg.__dict__["_ctrl_set"] = c
    cfg.__dict__["_root"] = root
    return c


def _drive_pair(cfg, i, k, s) -> None:
    """BIDIR 2: input k (source net s) driven by a signal none of the mux's other inputs
    carries, then one other input (rotated by the config) driven by a different signal."""
    g = cfg.g
    ctrl = _ctrl(cfg)
    root = cfg.__dict__["_root"]
    fan = MM(i).fan_in
    others = [g.src(i, j) for j in range(fan) if j != k and not g.forbidden(i, j)]
    others = [x for x in others if x is not None and x != s]
    if not drive_input(cfg, s, avoid={root[x] for x in others if x in ctrl}):
        return
    r = root.get(s)
    order = [(k + 1 + getattr(cfg, "bias", 0) + j) % fan for j in range(fan)]
    for j in order:
        if j == k or g.forbidden(i, j):
            continue
        x = g.src(i, j)
        if x is None or x == s:
            continue
        if x in ctrl and root.get(x) != r:
            BIDIR_STATS["pair already"] += 1
            return
        # bidirfix: mux i does not select x, so its path is not observed: no open codes (R5)
        if x not in ctrl and drive_input(cfg, x, avoid={r}, take_open=not opt("bidirfix")):
            BIDIR_STATS["pair routed"] += 1
            return
    BIDIR_STATS["pair failed"] += 1


def _fixed_pred_cost(g) -> dict:
    fp = g.__dict__.get("_fpc")
    if fp is None:
        fp = defaultdict(list)
        for a, lst in g.fixed.items():
            for b, c in lst:
                fp[b].append((a, c))
        g.__dict__["_fpc"] = fp
    return fp


def drive_input(cfg, net: str, avoid=frozenset(), take_open: bool = True) -> bool:
    """Route backward from net to a net with a pad-driven signal (_ctrl) through free muxes,
    wires and non-constant LUTs (Dijkstra; a free mux costs 1, a LUT 2; BIDIR 2: 0.4 on an
    open code, 4 on another code of a mux with open codes; take_open False, a path nothing
    observes: 4 on every code of a mux with open codes); the muxes of the path get their
    codes. The path's nets carry the signal it starts from (--opt bidirfix: a LUT output on
    it a new one, as _ctrl roots them). avoid: signals (_ctrl roots) not to end on. True if
    net is driven by a signal not in avoid (already, or by the new path)."""
    g = cfg.g
    ctrl = _ctrl(cfg)
    root = cfg.__dict__["_root"]
    if net in ctrl:
        ok = root.get(net) not in avoid
        BIDIR_STATS["already" if ok else "same signal"] += 1
        return ok
    if avoid and all(root.get(n) in avoid for n in ctrl):   # no other signal in this config (one input pad):
        BIDIR_STATS["failed"] += 1                          # the search below could not end
        return False
    ow = getattr(cfg, "_open_work", None) if BIDIR >= 2 else None
    om = cfg._open_muxes(ow) if ow else set()
    const = _const_nets(cfg)
    lutcut = cfg.__dict__.get("_lutcut", ())
    fpc = _fixed_pred_cost(g)
    jb = cfg.__dict__.get("_jit") if opt("jitback") else None
    dist, prev, pq, pops = {net: 0.0}, {}, [(0.0, net)], 0
    end = None
    while pq:
        d, n = heapq.heappop(pq)
        if d > dist.get(n, 1e18):
            continue
        if n in ctrl and root.get(n) not in avoid:
            end = n
            break
        if n in ctrl:
            continue   # an avoided signal: not through it either
        pops += 1
        if pops > BACK_MAX_POP:
            BIDIR_STATS["failed"] += 1
            return False
        cand = []
        for a, c in () if n in lutcut else fpc.get(n, ()):   # a cut I0a / I0b: no edge into it
            if c > 0 and n in const:
                continue   # a constant LUT: its inputs do not drive its output
            cand.append((a, c, None, c > 0))   # c > 0: a LUT, its output a signal of its own
        i = g.mux_of.get(n)
        if i is not None and MM(i).model != "direct":
            if i in cfg.sel:
                s0 = g.src(i, cfg.sel[i])
                if s0 is not None:
                    cand.append((s0, 0.0, None, False))
            else:
                for k in range(MM(i).fan_in):
                    if g.forbidden(i, k):
                        continue
                    s0 = g.src(i, k)
                    if s0 is not None:
                        if not ow:
                            c = 1.0
                        elif not take_open:
                            c = 4.0 if i in om else 1.0
                        else:
                            c = 0.4 if ow.get((*i, k)) else 4.0 if i in om else 1.0
                        if jb:   # observe.py jitback: the route jitter on backward paths too
                            c += jb[g.pos[i]]
                        cand.append((s0, c, (i, k), False))
        for a, c, step, lut in cand:
            nd = d + c
            if nd < dist.get(a, 1e18):
                dist[a] = nd
                prev[a] = (n, step, lut)
                heapq.heappush(pq, (nd, a))
    if end is None:
        BIDIR_STATS["failed"] += 1
        return False
    steps, edges, n = [], [], end   # edges: (driver, driven, a LUT between), from end to net
    while n != net:
        nn, step, lut = prev[n]
        if step is not None:
            steps.append(step)
        edges.append((n, nn, lut))
        n = nn
    before = cfg.sel.mark()
    for i, k in steps:
        if not cfg.assign(i, k):
            _undo(cfg, before)
            BIDIR_STATS["failed"] += 1
            return False
    r = root[end]
    for a, b, lut in edges:   # bidirfix: roots as _ctrl gives them, a LUT output a new signal (R5)
        r = b if lut and opt("bidirfix") else r
        ctrl.add(b)
        root[b] = r
    BIDIR_STATS["routed"] += 1
    return True


def route_net(cfg: Cfg, net: str) -> bool:
    """Route a net (not a mux output) to an observed net."""
    if cfg.obs_has(net):
        return True
    banned: set = set()
    for _ in range(6):
        path = cfg.route(net, {}, banned)
        if path is None:
            return False
        done = []
        for i2, k2 in path:
            if cfg.assign(i2, k2):
                done.append(i2)
            else:
                banned.add((i2, k2))
                break
        else:
            cfg._mark(cfg.last_end)
            return True
        for i2 in done:
            del cfg.sel[i2]
    return False


def route_to(cfg: Cfg, src: str, targets: set, wires_only: bool = False) -> bool:
    """Route net `src` to one of the nets in `targets` (point to point) through free muxes;
    wires_only: never through a BEL (the target gets exactly the value of src)."""
    cfg.push_obs(targets)
    cfg.wires_only = wires_only
    try:
        banned: set = set()
        for _ in range(6):
            path = cfg.route(src, {}, banned)
            if path is None:
                return False
            done = []
            for i2, k2 in path:
                if cfg.assign(i2, k2):
                    done.append(i2)
                else:
                    banned.add((i2, k2))
                    break
            else:
                return True
            for i2 in done:
                del cfg.sel[i2]
        return False
    finally:
        cfg.pop_obs()
        cfg.wires_only = False
        end = getattr(cfg, "last_end", None)
        if end is not None and cfg.obs_has(end):
            cfg._mark(end)


CHAINS = 1   # --chains: chains per row


def lut_rank(arr, t, side: int, n: int = 3, avoid=()) -> list:
    """The n LUT4AB tiles nearest to a RegFile / BRAM at t: same row on the side (-1 west,
    +1 east) first by distance, then any by distance (hops, then y, x)."""
    luts = [u for u in arr.lut_tiles if u not in avoid]
    same = sorted((u for u in luts if u[1] == t[1] and (u[0] - t[0]) * side > 0), key=lambda u: abs(u[0] - t[0]))
    rest = sorted((u for u in luts if u not in same), key=lambda u: (abs(u[0] - t[0]) + abs(u[1] - t[1]), u[1], u[0]))
    return (same + rest)[:n]


def pads_near(arr, y: int, names, avoid=()) -> list:
    """Pad nets of the W_IO tiles, rows nearest to y first; avoid: nets left out (the reset
    pad of an SR-pulse config)."""
    rows = sorted({t[1] for t in arr.io_tiles}, key=lambda yy: (abs(yy - y), yy))
    return [n for yy in rows for q in names if (n := arr.canon((-1, yy), q)) not in avoid]


def pad_port(arr, net):
    """(W_IO tile, PADS_IN port) of a border input, given as its PAD/ name or its fabric-side
    net (A_O / B_O of the W_IO); None for any other net."""
    from fabtest.model import wio_model as wm
    for j, n in enumerate(arr.border_in):
        t, p = arr.io_tiles[j // len(wm.PADS_IN)], wm.PADS_IN[j % len(wm.PADS_IN)]
        if net in (n, arr.canon(t, p.removesuffix("_top"))):
            return t, p
    return None


def stim_pads(cfg) -> list:
    """The border inputs that carry test signals: not the reset pad, not the driving pads (pindir)."""
    no = {getattr(cfg, "sr_pad", None)} | cfg.__dict__.get("pin_drv", set())
    return [p for p in cfg.g.arr.border_in if p not in no]


def mem_src(cfg, q: str) -> str:
    """Where the route of a memory pin driven by pad q (its A_O / B_O net) starts: with --opt
    memq=1 (and wioreg) at the pad's input flop A_Q / B_Q. Every memory pin then gets its
    values one clock later, all together, and the reset pulse waits one vector more."""
    if not (opt("memq") and getattr(cfg.g.arr, "wq", False)):
        return q
    m = cfg.g.__dict__.get("_memq")
    if m is None:
        arr = cfg.g.arr
        m = cfg.g.__dict__["_memq"] = {arr.canon(t, f"{p}_O"): arr.canon(t, f"{p}_Q") for t in arr.io_tiles for p in "AB"}
    return m[q]


def _helper_lut(cfg, t, x, val: dict, routes, bias: int):
    """LUT x of tile t as a helper: its table val and the routes [(source, target)], its other
    inputs 0. Returns None when it fits, else a function (nothing is routed then)."""
    arr = cfg.g.arr
    before, n_before = cfg.sel.mark(), {v: len(cfg.consts[v]) for v in (0, 1)}
    cfg.lut_const.setdefault(t, {})[x] = val
    if val.get("ff"):
        cfg.add_cut(arr.canon(t, f"L{x}_O"))
    used = {dst for _, dst in routes}
    rest = [n for n in (arr.canon(t, f"L{x}_I{j}") for j in range(4)) if n not in used]
    if all(route_to(cfg, a, {b}, True) for a, b in routes) and route_const(cfg, 0, rest, t, bias):
        return None

    def undo():
        _undo(cfg, before)
        _drop_consts(cfg, n_before)
        cfg.lut_const[t].pop(x, None)
        if val.get("ff"):
            cfg.del_cut(arr.canon(t, f"L{x}_O"))
    undo()
    return undo


def held_bit(cfg, cands, target: str, one: int, tiles, bias: int) -> bool:
    """--opt brc: target from a LUT flop that takes an input of cands every
    clock, held by the reset pad (as in toggle_bit0) at 0 until the pulse, with a NOT behind it
    where the init writes need a 1. One helper LUT, or two."""
    arr, g = cfg.g.arr, cfg.g
    t0, p0 = pad_port(arr, cfg.sr_pad)
    rst = arr.canon(t0, p0.removesuffix("_top"))
    for t, x in list(_free_luts(cfg, tiles, bias))[:8]:
        sr = g.src((t, f"L{x}_SR"), 1) if (t, f"L{x}_SR") in g.pos else None
        if sr is None:
            continue
        q = arr.canon(t, f"L{x}_O")
        for src in list(cands)[:3]:
            b1, n1 = cfg.sel.mark(), {v: len(cfg.consts[v]) for v in (0, 1)}
            if _helper_lut(cfg, t, x, {"tt": 0xAAAA, "ff": 1},
                           [(rst, sr), (mem_src(cfg, src), arr.canon(t, f"L{x}_I0"))] + ([] if one else [(q, target)]), bias):
                continue
            if not one or any(not _helper_lut(cfg, t2, x2, {"tt": 0x5555}, [(q, arr.canon(t2, f"L{x2}_I0")),
                                                                         (arr.canon(t2, f"L{x2}_O"), target)], bias)
                              for t2, x2 in list(_free_luts(cfg, tiles, bias))[:8]):
                cfg.rst_hold = True
                cfg.sr_early.add(t)
                return True
            _undo(cfg, b1)
            _drop_consts(cfg, n1)
            cfg.lut_const[t].pop(x, None)
            cfg.del_cut(q)
    return False


def toggle_bit0(cfg, cands, bp: dict, tiles, bias: int):
    """--opt brtog: write address bit 0 of a BlockRAM = pad XOR a LUT flop that toggles every clock,
    read bit 0 its NOT, so two writes in a row never hit the same word. The flop's tile gets the
    reset from the pad's direct input (not its flop, one clock later): 0 from the first vector to
    the pulse, when the init writes need the pad's own address. Three helper LUTs. Returns the
    pad, None when it does not fit (nothing routed then)."""
    arr, g = cfg.g.arr, cfg.g
    t0, p0 = pad_port(arr, cfg.sr_pad)
    rst = arr.canon(t0, p0.removesuffix("_top"))

    def attempt(t, x, val, routes):
        return _helper_lut(cfg, t, x, val, routes, bias)

    for t, x in list(_free_luts(cfg, tiles, bias))[:8]:
        sr = g.src((t, f"L{x}_SR"), 1) if (t, f"L{x}_SR") in g.pos else None
        if sr is None:
            continue
        q = arr.canon(t, f"L{x}_O")
        b1, n1 = cfg.sel.mark(), {v: len(cfg.consts[v]) for v in (0, 1)}
        if attempt(t, x, {"tt": 0x5555, "ff": 1}, [(rst, sr), (q, arr.canon(t, f"L{x}_I0"))]):
            continue
        for src in list(cands)[:4]:
            for t2, x2 in list(_free_luts(cfg, tiles, bias))[:8]:
                b2, n2 = cfg.sel.mark(), {v: len(cfg.consts[v]) for v in (0, 1)}
                o2 = arr.canon(t2, f"L{x2}_O")
                if attempt(t2, x2, {"tt": 0x6666}, [(o2, bp["wr_addr"][0]), (mem_src(cfg, src), arr.canon(t2, f"L{x2}_I0")),
                                                    (q, arr.canon(t2, f"L{x2}_I1"))]):
                    continue
                for t3, x3 in list(_free_luts(cfg, tiles, bias))[:8]:
                    if not attempt(t3, x3, {"tt": 0x5555}, [(arr.canon(t3, f"L{x3}_O"), bp["rd_addr"][0]),
                                                            (o2, arr.canon(t3, f"L{x3}_I0"))]):
                        cfg.rst_hold = True
                        cfg.sr_early.add(t)
                        return src
                _undo(cfg, b2)
                _drop_consts(cfg, n2)
                cfg.lut_const[t2].pop(x2, None)
        _undo(cfg, b1)
        _drop_consts(cfg, n1)
        cfg.lut_const[t].pop(x, None)
        cfg.del_cut(q)
    return None


def sr_avoid(cfg) -> set:
    """The reset pad of an SR-pulse config and its fabric-side net (A_O / B_O of its W_IO):
    no RegFile / BlockRAM pin takes it (a write enable or address stuck after the first
    vector leaves the memory unwritten: X reads into the chains). With pindir the driving
    pads too (cfg.pin_avoid)."""
    if getattr(cfg, "sr_pad", None) is None:
        return set()
    from fabtest.model import wio_model as wm
    arr = cfg.g.arr
    j = arr.border_in.index(cfg.sr_pad)
    t, p = arr.io_tiles[j // len(wm.PADS_IN)], wm.PADS_IN[j % len(wm.PADS_IN)]
    return {cfg.sr_pad, arr.canon(t, p.removesuffix("_top"))} | cfg.__dict__.get("pin_avoid", set())


def _rot(seq, k: int) -> list:
    seq = list(seq)
    return seq[k % len(seq):] + seq[:k % len(seq)] if seq else seq


CONST_RADIUS = 2   # tiles: a pinned pin takes an existing constant this close before a new one
BRAM_MAX_POP = 60000   # route cap for the BlockRAM pins (pads are far from the BRAM column)


def letters(bias: int) -> list:
    """LUT letters for constant / helper LUTs in config `bias` (rotated: different LUTs leave
    the chains in different configs)."""
    return _rot("HGFEDCBA", 3 * bias)


def _undo(cfg, before: int) -> None:
    """Remove the selects made since the mark before (cfg.sel.mark())."""
    for q in cfg.sel.since(before):
        del cfg.sel[q]


def _free_luts(cfg, tiles, bias):
    """(tile, letter) not yet used as a constant or helper LUT, in rotation order."""
    for t in tiles:
        for x in letters(bias):
            if x not in cfg.lut_const.get(t, {}) and x not in getattr(cfg, "lut_ci", {}).get(t, ()):
                yield t, x


def _drop_consts(cfg, n_before: dict) -> None:
    """Forget the constant LUTs created since n_before (their routes were undone): the LUTs
    are free again (no constant, not cut)."""
    for v, n in n_before.items():
        for t, out in cfg.consts[v][n:]:
            x = out.rsplit("/", 1)[1][1]
            cfg.lut_const.get(t, {}).pop(x, None)
            cfg.del_cut(out)
        del cfg.consts[v][n:]


def _tile_of(arr, net: str):
    """The tile of a fabric net (<tile name>/<local>), or None (a pad)."""
    m = arr.__dict__.get("_tile_by_name")
    if m is None:
        m = arr._tile_by_name = {arr.tn(t): t for t in arr.tiles}
    return m.get(net.split("/", 1)[0])


def route_const(cfg, val: int, targets: list, near, bias: int) -> bool:
    """Route the constant val (0 / 1) to every net of targets (wires only, one source for
    all): an existing constant of the config pool (cfg.consts) within CONST_RADIUS of the
    targets' tile (else `near`), nearest first, else a new constant LUT in one of the LUT
    tiles nearest to it (tile and letter rotated by bias). A constant 0 is a LUT with table 0 (X inputs are fine: 0 & X
    = 0); a 1 needs its four inputs from a 0 (with X inputs an all-ones table gives X in the
    gates)."""
    arr = cfg.g.arr
    near = _tile_of(arr, targets[0]) or near   # the pins' tile (a macro spans several)

    def dist(t):
        return abs(t[0] - near[0]) + abs(t[1] - near[1])

    def to_all(src):
        before = cfg.sel.mark()
        if all(route_to(cfg, src, {n}, True) for n in targets):
            return True
        _undo(cfg, before)
        return False
    for t, net in sorted(cfg.consts[val], key=lambda e: (dist(e[0]), e[1])):
        if dist(t) <= CONST_RADIUS and to_all(net):
            return True
    ranked = _rot(lut_rank(arr, near, -1, 3), bias)
    for t, x in _free_luts(cfg, ranked, bias):
        out = arr.canon(t, f"L{x}_O")
        before = cfg.sel.mark()
        n_before = {v: len(cfg.consts[v]) for v in (0, 1)}
        if not to_all(out):   # the targets first, before the LUT's own inputs take the wires
            continue
        if val == 1 and not route_const(cfg, 0, [arr.canon(t, f"L{x}_I{j}") for j in range(4)], t, bias):
            _undo(cfg, before)
            _drop_consts(cfg, n_before)
            continue
        cfg.lut_const.setdefault(t, {})[x] = val
        cfg.add_cut(out)
        cfg.consts[val].append((t, out))
        return True
    return False


def sr_pad(arr, bias: int):
    """The reset pad of config `bias` (SR_PULSE, a fabric), rotated over the border inputs;
    None without the SR pulse."""
    pads = list(getattr(arr, "border_in", ()))
    if OPTS and lutmodes.free_pad(bias):   # --opt combpad: a fully combinational config needs no reset
        return None
    return pads[bias % len(pads)] if SR_PULSE and getattr(arr, "fabric", False) and pads else None


def sr_tree(cfg) -> tuple[int, int]:
    """Route the reset pad to the J_SR input of the LUT SR muxes of every LUT4AB tile (wires
    only, nearest rows first; a route reuses the tree so far at no cost) and select it (code
    1) on the tile's eight SR muxes; a tile it does not reach keeps SR = GND. The tree is
    pinned (never moved by loop repair). Returns (tiles reached, tiles not reached)."""
    from fabtest.model import wio_model as wm
    arr, g = cfg.g.arr, cfg.g
    j = arr.border_in.index(cfg.sr_pad)
    py = arr.io_tiles[j // len(wm.PADS_IN)][1]
    before0 = cfg.sel.mark()
    miss = 0
    cap = g.max_pop
    if opt("srfix", 1):   # the far-route cap of the BlockRAM pins: the route cap alone leaves most
        g.max_pop = BRAM_MAX_POP   # tiles unreached (demo 10 of 84, F4 9-11 of 15); all are reachable
    for t in sorted(arr.lut_tiles, key=lambda t: (abs(t[1] - py), t[0], t[1])):
        srs = [(t, f"L{x}_SR") for x in sc.LUTS]
        tgt = g.src(srs[0], 1) if srs[0] in g.pos else None   # J_SR_END0 (code 0: GND)
        if tgt is None:
            continue
        before = cfg.sel.mark()
        if t not in getattr(cfg, "sr_early", ()) and not route_to(cfg, cfg.sr_pad, {tgt}, True):   # early: brtog
            miss += 1
            continue
        for i in srs:
            if i in cfg.sel:
                del cfg.sel[i]
        if all(cfg.assign(i, 1) for i in srs):
            cfg.sr_tiles.add(t)
            continue
        for i in srs:   # back to SR = GND, the route undone
            if i in cfg.sel:
                del cfg.sel[i]
            cfg.assign(i, 0)
        _undo(cfg, before)
        miss += 1
    g.max_pop = cap
    cfg.pinned = set(getattr(cfg, "pinned", ())) | (cfg.sel.since(before0))
    return len(cfg.sr_tiles), miss


LIN_MASKS = (1, 2, 4, 3, 5, 6, 7)   # rfinit=1: the init roles parity(j & m), m = 1 .. 7


def lin_role(m: int, n: int) -> list[int]:
    """Init role parity(j & m) over n vectors (m = 1 / 2 / 4: j & 1, (j >> 1) & 1, (j >> 2) & 1)."""
    return [bin(j & m).count("1") & 1 for j in range(n)]


TRIPLES = [t for t in itertools.permutations(LIN_MASKS, 3) if t[2] != t[0] ^ t[1]]   # (1, 2, 4) first


def bram_triples(wsrc: list, bram: list, fixed: dict, cap: int = 20000) -> list:
    """rfinit=1: a role mask triple per BlockRAM (bram: per BlockRAM [pad of write address bit
    0, of the even, of the odd data bits], None for a missing one). Any three linearly
    independent masks parity(j & m) give every (word, half / byte) combination in the eight
    init vectors, as (1, 2, 4) does; the triples are chosen (depth-first, at most cap nodes,
    BlockRAM 0 first, (1, 2, 4) first) so that the fewest RegFiles have both write address pads
    on the same role (they would write 2 words only). fixed: pads with another role (bits)."""
    pairs = [(p, q) for p, q in wsrc if p is not None and q is not None and p != q]
    owner = {q: (i, j) for i, b in enumerate(bram) for j, q in enumerate(b) if q is not None}

    def val(q, pick):   # the pad's role as far as known: a mask, fixed bits, None (free)
        if q in owner:
            i, j = owner[q]
            return ("m", pick[i][j]) if i < len(pick) else None
        return ("f", tuple(fixed[q])) if q in fixed else None

    def cost(pick):
        return sum(1 for p, q in pairs if (a := val(p, pick)) is not None and a == val(q, pick))
    best = [TRIPLES[0]] * len(bram)
    best_c, nodes = cost(best), 0

    def dfs(pick):
        nonlocal best, best_c, nodes
        nodes += 1
        c = cost(pick)
        if c >= best_c or nodes > cap:
            return
        if len(pick) == len(bram):
            best, best_c = list(pick), c
            return
        for t in TRIPLES:
            dfs(pick + [t])
            if best_c == 0 or nodes > cap:
                return
    if best_c:
        dfs([])
    return best


def rf_init_roles(cfg: Cfg, wsrc: list, bram: list = ()) -> int:
    """rfinit=1: init roles for the pads on the RegFiles' write address bits 0 / 1 (wsrc: per
    RegFile [pad of bit 0, pad of bit 1], None for a constant), so that every word a RegFile
    uses is written in the init vectors, before the SR pulse. bram: per BlockRAM its init pads
    [write address bit 0, even, odd data bits] (8 init vectors only): their roles become the
    mask triples of bram_triples. A pad without a role then gets a role parity(j & m)
    (LIN_MASKS), the first that, with the roles the RegFile's other pad has, gives every
    address combination; a pad that already has a role keeps it. With meminit=2 the pulse
    moves to the end of the RegFile writes. Returns the RegFiles still missing a word."""
    n = MEM_INIT_N
    roles = [lin_role(m, n) for m in LIN_MASKS]
    if bram:
        owned = {q for b in bram for q in b}
        fixed = {q: b for q, b in cfg.mem_init.items() if q not in owned}
        for b, t in zip(bram, bram_triples([list(w) for w in wsrc], bram, fixed)):
            for q, m in zip(b, t):
                if q is not None:
                    cfg.mem_init[q] = lin_role(m, n)

    def span(pads):   # vectors until every combination of the pads' init values was seen
        bits = [cfg.mem_init[q] for q in pads]
        seen = set()
        for j in range(min(len(b) for b in bits)):
            seen.add(tuple(b[j] for b in bits))
            if len(seen) == 1 << len(pads):
                return j + 1
        return None
    if opt("rfinit") >= 2:   # the free pads together: a pad on several RegFiles avoids every partner's role
        pairs = [(p, q) for p, q in wsrc if p is not None and q is not None and p != q]
        free = sorted({q for pq in pairs for q in pq if q not in cfg.mem_init})
        for _round in range(4):
            for q in free:
                cfg.mem_init.pop(q, None)
                part = [b if a == q else a for a, b in pairs if q in (a, b)]
                cfg.mem_init[q] = min(roles, key=lambda r: sum(cfg.mem_init.get(o) == r for o in part))
    miss, need = 0, 0
    for w in wsrc:
        pads = list(dict.fromkeys(q for q in w if q is not None))   # one pad on both bits: 2 words
        if not pads:
            continue
        for q in pads:
            if q in cfg.mem_init:
                continue
            for r in roles:
                cfg.mem_init[q] = r
                if all(o in cfg.mem_init for o in pads) and span(pads) is None:
                    continue   # this role repeats the other pad's: the next one
                break
        m = span(pads)
        if m is None:
            miss += 1
        else:
            need = max(need, m)
    if opt("meminit") == 2 and need:
        cfg.mem_rst_at = max(getattr(cfg, "mem_rst_at", 0), need - 1)
    return miss


RF_PROTO_BITS = 2   # rfproto=1: RegFile address bits on pads per config (the tile testbench's Dz)


def rf_proto_roles(n: int = RF_PROTO_BITS) -> dict:
    """rfproto=1: the pad values of the RegFile ordered address protocol on n address bits,
    one list of 2n + 3 vectors per role: W(0), W(2^i) i < n, W_en = 0 at word 0 with other
    data, W(0) again, R(2^i) with W_en = 0 and other data offered at 2^i (the read address is
    the write address). a<i>: address bit i of the pair, "we": W_en, "f" / "n": a data bit
    that is 0 / 1 in word 0 and the other value in the 2^i words, "h": a data bit held at 0."""
    cyc = 2 * n + 3
    roles = {f"a{i}": [int(v in (1 + i, n + 3 + i)) for v in range(cyc)] for i in range(n)}
    roles["we"] = [1] * (n + 1) + [0, 1] + [0] * n
    roles["f"] = [0] + [1] * (n + 1) + [0] * (n + 1)
    roles["n"] = [1 - v for v in roles["f"]]
    roles["h"] = [0] * cyc
    return roles


def rf_proto_pins(cfg: Cfg, r, p: dict, bias: int, ri: int, wsrc: list, rffix, stat: list) -> tuple[int, int]:
    """rfproto=1: the pins of RegFile r (rf_pins entry p). Address bits d0, d1 (rotating with
    the config) from one pad each on W, A and B (wires only), the other three a constant of
    (7 * bias) mod 32 on all three ports; W_en from a pad; data bit k from a pad (bit bias mod 4
    held, the others flip). A pad takes a pin only when it has no protocol role yet or the
    same one (cfg.rf_proto); a data bit takes any pad after that, then (rffix) a constant.
    wsrc gets the two address pads (rf_init_roles), stat counts address and W_en pads.
    Returns (links, fails)."""
    arr = cfg.g.arr
    b = bias + ri
    links = fails = 0
    role = cfg.rf_proto
    pads = _rot(pads_near(arr, r[1], ("A_O", "B_O"), sr_avoid(cfg)), b)

    def fits(want):
        return [q for q in pads if role.get(q, want) == want]
    d0 = b % 5
    drv = (d0, (d0 + 1 + (bias // 5) % 4) % 5)
    wsrc.append([None, None])
    for j, i in enumerate(drv):
        nets = [p[port][i] for port in "WAB"]
        got = None
        for src in fits(f"a{j}")[:6]:
            before = cfg.sel.mark()
            if all(route_to(cfg, mem_src(cfg, src), {n}, True) for n in nets):
                got = src
                break
            _undo(cfg, before)
        if got is not None:
            role[got] = f"a{j}"
            wsrc[-1][j] = got
            links += 3
            stat[0] += 1
        elif any(route_const(cfg, v, nets, r, b) for v in (0, 1)):
            links += 3
        else:
            fails += 1
    base = (7 * bias) % 32
    for i in range(5):
        if i in drv:
            continue
        want = (base >> i) & 1
        if any(route_const(cfg, v, [p[port][i] for port in "WAB"], r, b) for v in (want, 1 - want)):
            links += 3
        else:
            fails += 1
    src = next((q for q in fits("we")[:6] if route_to(cfg, mem_src(cfg, q), {p["en"]}, True)), None)
    if src is not None:
        role[src] = "we"
        links += 1
        stat[1] += 1
    elif route_const(cfg, 1, [p["en"]], r, b):
        links += 1
    else:
        fails += 1
    for k in range(4):
        want = "h" if k == bias % 4 else "fn"[k % 2]
        cands = _rot(pads, k)
        ok = [q for q in cands if role.get(q, want) == want]
        src = next((q for q in ok if route_to(cfg, mem_src(cfg, q), {p["D"][k]}, True)), None)
        if src is not None:
            role[src] = want
            links += 1
        elif any(route_to(cfg, mem_src(cfg, q), {p["D"][k]}, True) for q in cands if q not in ok):
            links += 1
        elif rffix and any(route_const(cfg, v, [p["D"][k]], r, b) for v in (k & 1, 1 - (k & 1))):
            links += 1
        else:
            fails += 1
    return links, fails


def rf_proto_ini(arr, cfg, sels: dict) -> None:
    """rfproto=1: "__ini" values of the protocol pads (cfg.rf_proto) up to the end of the
    protocol, which starts in the vector after the SR pulse: before it a pad keeps its
    BlockRAM / RegFile init values (cfg.mem_init), W_en pads are 1 (the init writes), every
    other vector the config's own (stimuli.base_vectors), then the role's protocol values."""
    from fabtest.sim import stimuli
    at = 0
    for t in arr.io_tiles:
        if "__rst" in sels.get(t, {}):
            at = sels[t].get("__rst_at", 0)
    start = (min(at) if isinstance(at, list) else at) + 1
    roles = {**rf_proto_roles(), **br_proto_roles()}
    if start + len(roles["we"]) > arr.NS:
        return
    base = stimuli.base_vectors(arr, sels)
    for q, rl in cfg.rf_proto.items():
        t, pp = pad_port(arr, q)
        j = arr.border_in.index(f"PAD/{arr.out_or_pad(t, pp)}")
        init = cfg.mem_init.get(q, ())
        bits = [init[v] if v < len(init) else 1 if rl == "we" else (base[v] >> j) & 1 for v in range(start)]
        sels[t].setdefault("__ini", {})[pp] = bits + roles[rl]


def br_proto_roles() -> dict:
    """brproto=1: the pad values of the BlockRAM ordered address protocol, 7 vectors as the
    RegFile's (rf_proto_roles), on three address bits: "bb" bit 0 (write bb, read NOT bb
    through the 0x5555 helper LUT), "ba0" / "ba1" two of the bits 1..7 on both ports, "bf" /
    "bn" the even / odd data bits. With C4 = 1 every vector writes word (bb, ba0, ba1) and
    reads (NOT bb, ba0, ba1), never the word written: W(0), W(2), W(4) (data 0 / 1 / 1 on
    the even bits), R(0), W(0), R(2), R(4); a read vector writes a word with bit 0 = 1, which
    the protocol never reads."""
    rf = rf_proto_roles()
    return {"bb": [1 - v for v in rf["we"]], "ba0": rf["a0"], "ba1": rf["a1"], "bf": rf["f"], "bn": rf["n"]}


BR_INIT = {"bb": 1, "ba0": 2, "ba1": 4, "bf": 2, "bn": 4}   # brproto=1: init role masks (lin_role): all 8 words
BR_ALIAS = {"ba0": "a0", "ba1": "a1", "bf": "f", "bn": "n"}   # RegFile roles with the same protocol values


def br_fits(cfg, cand: list, want: str) -> list:
    """brproto=1: the pads of cand that may take protocol role want: a pad with that role or
    its RegFile alias (same values after the pulse), or with no role, and with no init values
    yet or the role's own (BR_INIT)."""
    ini = lin_role(BR_INIT[want], MEM_INIT_N)
    ok = (want, BR_ALIAS.get(want, want))
    return [q for q in cand if cfg.rf_proto.get(q, want) in ok and cfg.mem_init.get(q, ini) == ini]


def br_take(cfg, q, want: str) -> None:
    """brproto=1: pad q takes role want (a RegFile alias role stays) and its init values (MEM_INIT_N
    vectors; a RegFile write address pad keeps them, rf_init_roles)."""
    cfg.rf_proto.setdefault(q, want)
    cfg.mem_init[q] = lin_role(BR_INIT[want], MEM_INIT_N)


def link_pins(cfg: Cfg, t, x) -> list:
    """The input pins (0..3) of LUT x of tile t that a chain link may enter, in order (a hook
    for restrictions such as a carry stopper's): all four, I0 not in carry mode (it reads Ci)."""
    return [j for j in range(4) if j or x not in cfg.lut_ci.get(t, ())]


def const_code(i, name: str) -> int | None:
    """The code of mux i whose input is the constant `name` (GND / VCC), or None."""
    return next((k for k, s_ in enumerate(MM(i).inputs) if s_.kind == "const" and s_.port.startswith(name)),
                None)


def backbone(cfg: Cfg, bias: int = 0, ci=()) -> dict:
    """_backbone, with the route cap restored whatever happens inside (it swaps in the far
    cap for the RegFile / BlockRAM routes: REVIEW R7)."""
    cap = cfg.g.max_pop
    try:
        return _backbone(cfg, bias, ci)
    finally:
        cfg.g.max_pop = cap


def _backbone(cfg: Cfg, bias: int = 0, ci=()) -> dict:
    """Observation backbone: per row, the LUTs of the row linked into one chain
    (each LUT output routed into an input of the next LUT, from the east tile to
    the west tile, LA..LH within a tile, rotated by bias), the chain end routed
    to the border (a W_IO pad in a fabric). With XOR LUTs every input of a chain
    LUT is then observable at the border. RegFiles and BlockRAMs are pinned to defined
    values first, from constants shared through the config (route_const) and helper LUTs
    in nearby tiles, both rotated per config. ci: (tile, LUT) in carry mode, I0 from Ci (a
    carry graph only: their I0a cut, every other LUT's I0b). Returns a report."""
    arr = cfg.g.arr
    links = fails = 0
    cfg.lut_const = {}
    cfg.consts = {0: [], 1: []}
    cfg.set_cut(())
    cfg.lut_ci = {}
    cfg.sr_pad, cfg.sr_tiles = sr_pad(arr, bias), set()   # SR_PULSE: chosen now (_ctrl), routed last
    cfg.mem_init = {}   # MEM_INIT: BlockRAM pad net -> its values in the first MEM_INIT_N vectors
    cfg.rst_hold = False   # brtog: the reset pad 1 through the init vectors
    cfg.sr_early = set()   # brtog: the tiles whose reset is routed already
    cfg.rf_proto = {}   # rfproto=1: pad net -> its protocol role (rf_proto_roles)
    mi2 = opt("meminit") in (2, 3) and MEM_INIT and cfg.sr_pad is not None
    cfg.__dict__.pop("mem_rst_at", None)   # meminit=2: the SR pulse vector (fill: "__rst_at")
    cfail = dmiss = 0                      # meminit=2: C bits at GND against the plan, data bits missed
    if getattr(cfg.g, "ci_nodes", None):
        ci, cuts = set(ci), set()
        for k, (a, b) in cfg.g.ci_nodes.items():
            cuts.add(a if k in ci else b)
            if k in ci:
                cfg.lut_ci.setdefault(k[0], set()).add(k[1])
        cfg.set_cut(cuts)
        cfg.__dict__["_lutcut"] = cuts
    rf = getattr(arr, "rf_pins", {})
    br = getattr(arr, "bram_pins", {})
    for t in arr.lut_tiles:   # registered use (chain suite): EN = VCC, SR = GND
        for x in sc.LUTS:
            for pin, c in (("SR", "GND"), ("EN", "VCC")):
                k = const_code((t, f"L{x}_{pin}"), c)
                if k is not None:   # (no such input: left to the fill, REVIEW R7)
                    cfg.assign((t, f"L{x}_{pin}"), k)
    if OPTS:   # --opt carry: X stoppers and carry-mode LUTs (lutmodes, T2 carry graph only)
        lutmodes.carry_setup(cfg, bias)
    sel0 = cfg.sel.mark()
    pindir.setup(cfg, bias)   # --opt pindir: the pads' directions, routed first
    dir_pins = cfg.sel.since(sel0)
    # RegFile: W_en = 1, address bit 0 / 1 = pad on W, NOT pad on A and B (a NAND helper LUT:
    # 4 words per config, a read never returns a word before it is written once), bits 2..4
    # the config index on all three ports, data from pads: the RegFile is a 4-bit register
    # on a few words (AD = BD = D one clock later)
    rffix = opt("rffix") and rf
    if rffix:   # rffix=1: the far-route cap, a data bit without a pad gets a constant
        cap_rf, cfg.g.max_pop = cfg.g.max_pop, BRAM_MAX_POP
    fails_rf = fails
    rf_wsrc = []   # rfinit=1: per RegFile, the pads on its write address bits 0 / 1 (None: a constant)
    bram_init = []  # rfinit=1: per BlockRAM with 8 init vectors, its init pads (address, even, odd)
    rfp = opt("rfproto") and MEM_INIT and cfg.sr_pad is not None
    pstat = [0, 0]   # rfproto=1: address bits and W_en pins on a pad
    for ri, (r, p) in enumerate(rf.items()):
        if not arr.lut_tiles:
            break
        if rfp:
            l2, f2 = rf_proto_pins(cfg, r, p, bias, ri, rf_wsrc, rffix, pstat)
            links, fails = links + l2, fails + f2
            continue
        if route_const(cfg, 1, [p["en"]], r, bias + ri):
            links += 1
        else:
            fails += 1
        pads = _rot(pads_near(arr, r[1], ("A_O", "B_O"), sr_avoid(cfg)), bias + ri)
        helpers_t = _rot(lut_rank(arr, r, -1, 3), bias + ri)
        rf_wsrc.append([None, None])
        for i in range(2):
            got = False
            for src in pads[2 * i:2 * i + 6]:
                for t, x in _free_luts(cfg, helpers_t, bias + ri):
                    before = cfg.sel.mark()
                    n_before = {v: len(cfg.consts[v]) for v in (0, 1)}
                    if route_to(cfg, mem_src(cfg, src), {p["W"][i]}, True):
                        kin = next((kk for kk in range(4)
                                    if route_to(cfg, mem_src(cfg, src), {arr.canon(t, f"L{x}_I{kk}")}, True)), None)
                        if kin is not None and \
                                all(route_const(cfg, 1, [arr.canon(t, f"L{x}_I{j}")], t, bias + ri)
                                    for j in range(4) if j != kin) and \
                                all(route_to(cfg, arr.canon(t, f"L{x}_O"), {p[port][i]}, True) for port in "AB"):
                            cfg.lut_const.setdefault(t, {})[x] = {"tt": 0x7FFF}   # NAND: NOT pad
                            got = True
                            rf_wsrc[-1][i] = src
                            break
                    _undo(cfg, before)
                    _drop_consts(cfg, n_before)
                if got:
                    break
            if got:
                links += 7
            elif route_const(cfg, 0, [p[port][i] for port in "WAB"], r, bias + ri):
                links += 3
            else:
                fails += 1
        adr = bias % 8
        for i in range(2, 5):
            want = (adr >> (i - 2)) & 1
            if any(route_const(cfg, v, [p[port][i] for port in "WAB"], r, bias + ri) for v in (want, 1 - want)):
                links += 3
            else:
                fails += 1
        for k in range(4):   # write data from pad inputs (defined every vector)
            if any(route_to(cfg, mem_src(cfg, src), {p["D"][k]}, True) for src in _rot(pads, k)):
                links += 1
            elif rffix and any(route_const(cfg, v, [p["D"][k]], r, bias + ri) for v in (k & 1, 1 - (k & 1))):
                links += 1   # a constant: never an X source left to fill (X kept in the entries)
            else:
                fails += 1
    if rffix:
        cfg.g.max_pop = cap_rf
        fails_rf = fails - fails_rf
    # BRAM: C by the config index (write width C0 C1: 32 / 16 / 8 bit, read width C2 C3,
    # output register C5; C4 = 1: write every cycle, else wr_data[20] from a pad), the 0s
    # from the muxes' GND inputs; read address = write address (a constant, config index
    # mod 256) except bit 0: write p, read NOT p (a 0x5555 helper LUT): the read never meets
    # the write of the same cycle (undefined for the macro: X); write data from two pads
    def gnd(net):   # select the GND input of the mux driving net (RAM_IO OutPass inputs A, C)
        i = cfg.g.mux_of.get(net)
        if i is None:
            return False
        ks = [k for k, s_ in enumerate(MM(i).inputs) if s_.kind == "const" and s_.port.startswith("GND")]
        return bool(ks) and cfg.assign(i, ks[0])

    brp = opt("brproto") and MEM_INIT and cfg.sr_pad is not None
    bsel = [0, 0, 0]   # brsel=1: BlockRAMs with half / byte writes, data bits on other pads, of all
    cdyn = [0, 0]    # brc: C bits that switch, of all tried
    togs = [0, 0]    # brtog: BlockRAMs with the toggle flop, tries without a place for it
    bstat = [0, 0]   # brproto=1: BlockRAMs on the protocol, address bits on a role pad (2 each)
    rfw_all = {q for w in rf_wsrc for q in w if q is not None}   # brproto=1: RegFile address pads left out
    for k, bp in br.items():
        if not arr.lut_tiles:
            break
        (xr, y1) = bp["tiles"][0]
        near = (xr, y1)
        wrc, rdc, c5 = bias % 3, (bias // 3) % 3, (bias // 9) % 2
        if OPTS and lutmodes.free_pad(bias):   # combpad: output register on (no comb rd_data path)
            c5 = 1
        want = [wrc >> 1, wrc & 1, rdc >> 1, rdc & 1, 1, c5]
        if opt("brroll"):   # another address bit in the place of bit 0
            rl_ = (bias // 2 + bias // 16 + k) % 8
            bp = {**bp, **{a: [bp[a][(i + rl_) % 8] for i in range(8)] for a in ("wr_addr", "rd_addr")}}
        dyn = None   # brc: the C bit that switches, routed after the other pins
        if opt("brc") and MEM_INIT and cfg.sr_pad is not None and (bias % opt("brc") == 0 or lutmodes.pass_config(bias)):
            dyn = (bias // 2 + bias // 12 + k) % 6
        cap_c = cfg.g.max_pop
        if opt("rfinit") >= 2:   # C bits and address constants with the far cap (F4: C4 failed, a WE pad)
            cfg.g.max_pop = BRAM_MAX_POP
        before_c, nb_c = cfg.sel.mark(), {v: len(cfg.consts[v]) for v in (0, 1)}
        cval = [int(bool(want[j_]) and (j_ == dyn or route_const(cfg, 1, [bp["C"][j_]], near, bias + k)))
                for j_ in range(6)]
        if not all(gnd(n) for j_, n in enumerate(bp["C"]) if not cval[j_] and j_ != dyn):
            fails += 1
            cfg.g.max_pop = cap_c
            _undo(cfg, before_c)   # the C routes made so far would be pinned for nothing (R7)
            _drop_consts(cfg, nb_c)
            continue
        links += 6
        we_pad = not cval[4]
        # brproto=1: the protocol on this BlockRAM (32-bit writes, C4 = 1, 8 init vectors)
        bpo = brp and wrc == 0 and not cval[0] and not cval[1] and cval[4] and opt("meminit") != 2
        helpers_t = _rot(lut_rank(arr, near, -1, 3), bias + k)

        # brsel=1 with three inputs only: the data come from the pad of address bit 0, which says
        # nothing about the word written once a toggle flop flips the address
        few = opt("brsel") and 2 * cval[0] + cval[1] in (1, 2) and \
            len(pads_near(arr, y1, ("A_O", "B_O"), sr_avoid(cfg))) <= 3

        def bit0(cands):   # write address bit 0 from a pad, read bit 0 its NOT (a 0x5555 helper LUT)
            if opt("brtog") and (bias % opt("brtog") == 0 or few or opt("brtogp") and lutmodes.pass_config(bias)) and MEM_INIT and cfg.sr_pad is not None:
                src = toggle_bit0(cfg, cands, bp, helpers_t, bias + k)
                togs[src is None] += 1
                if src is not None:
                    return src
            for src in cands:
                for t, x in _free_luts(cfg, helpers_t, bias + k):
                    before = cfg.sel.mark()
                    n_before = {v: len(cfg.consts[v]) for v in (0, 1)}
                    if route_to(cfg, mem_src(cfg, src), {bp["wr_addr"][0]}, True) and \
                            route_to(cfg, mem_src(cfg, src), {arr.canon(t, f"L{x}_I0")}, True) and \
                            route_const(cfg, 0, [arr.canon(t, f"L{x}_I{j_}") for j_ in (1, 2, 3)], t, bias + k) and \
                            route_to(cfg, arr.canon(t, f"L{x}_O"), {bp["rd_addr"][0]}, True):
                        cfg.lut_const.setdefault(t, {})[x] = {"tt": 0x5555}
                        return src
                    _undo(cfg, before)
                    _drop_consts(cfg, n_before)
            return None
        n_tog = togs[0]
        drv, bcand, pa = (), [], None
        if bpo:   # bit 0 first: without its own pad (init j & 1) no protocol here
            bcand = _rot(pads_near(arr, y1, ("A_O", "B_O"), sr_avoid(cfg) | (rfw_all - set(cfg.rf_proto))), bias + k)
            # five role pads (bb, ba0, ba1, bf, bn), or no protocol: with fewer the address roles
            # take the data pads, and the chains then drive wr_data from rd_data (F1: reads X)
            bpo = len(bcand) >= 5
        if bpo:
            cap_a, cfg.g.max_pop = cfg.g.max_pop, BRAM_MAX_POP
            pa = bit0(br_fits(cfg, bcand, "bb"))
            cfg.g.max_pop = cap_a
            bpo = pa is not None
        if bpo:
            br_take(cfg, pa, "bb")
            bstat[0] += 1
            d0 = (bias + k) % 7
            drv = (1 + d0, 1 + (d0 + 1 + (bias // 7) % 6) % 7)
        adr = bias % 128
        for i in range(1, 8):   # address bits 1..7: the same constant on both ports
            if i in drv:   # brproto=1: one role pad on both ports
                rl = f"ba{drv.index(i)}"
                cap_a, cfg.g.max_pop = cfg.g.max_pop, BRAM_MAX_POP
                got = None
                for src in br_fits(cfg, bcand, rl)[:6]:
                    before = cfg.sel.mark()
                    if all(route_to(cfg, mem_src(cfg, src), {bp[port][i]}, True) for port in ("wr_addr", "rd_addr")):
                        got = src
                        break
                    _undo(cfg, before)
                cfg.g.max_pop = cap_a
                if got is not None:
                    br_take(cfg, got, rl)
                    bstat[1] += 1
                    links += 2
                    continue
            ok = (adr >> (i - 1)) & 1 and route_const(cfg, 1, [bp[port][i] for port in ("wr_addr", "rd_addr")],
                                                      near, bias + k)
            if ok or (gnd(bp["wr_addr"][i]) and gnd(bp["rd_addr"][i])):
                links += 2
            else:
                fails += 1
        we_rf = {q for q, v in cfg.rf_proto.items() if v == "we"}   # rfproto=1: 1 through the init
        pads = _rot(pads_near(arr, y1, ("A_O", "B_O"), sr_avoid(cfg) | set(cfg.mem_init) | we_rf), bias + k)
        cap, cfg.g.max_pop = cap_c, BRAM_MAX_POP
        tri = None   # pindir: too few inputs for three pads of its own: those of an earlier BlockRAM
        if not bpo:
            shared = [b for b in _rot(bram_init, k) if None not in b] \
                if pindir.on() and len(pads) < 3 and bram_init else []
            pa = bit0([b[0] for b in shared] or pads)
            tri = next((b for b in shared if b[0] == pa), None)
        if pa is None:
            fails += 1
            cfg.g.max_pop = cap
            continue
        links += 6
        n_init = MEM_INIT_N
        if mi2:   # the write width the C bits really got: 2 / 4 / 8 writes cover both words
            n_init = MEM_INIT_LEN[2 * cval[0] + cval[1]] if opt("meminit") == 2 else MEM_INIT_N
            cfail += sum(want[j_] and not cval[j_] for j_ in range(6))
        init = {}   # MEM_INIT: pad -> its values in the first n_init vectors
        init[pa] = [j_ & 1 for j_ in range(n_init)]
        ipads = [pa, None, None]   # rfinit=1: the init pads (rf_init_roles may give them other masks)
        # data: even bits from one pad, odd bits from another (the half / byte selects
        # wr_data[17:16] and [25:24] then take all four values)
        used = {pa}
        low = set()   # brsel=1: the data bits a half / byte write takes, routed after the select pads
        if opt("brsel") and not bpo and 2 * cval[0] + cval[1] in (1, 2):
            low = set(range(16 if cval[1] else 8))
        for par in (0, 1):
            bits = [i for i in range(par, 32, 2) if not (we_pad and i == 20) and i not in low]
            for src in [x for x in (br_fits(cfg, bcand, ("bf", "bn")[par]) if bpo else [tri[1 + par]] if tri else pads)
                        if x not in used]:
                before = cfg.sel.mark()
                got = [route_to(cfg, mem_src(cfg, src), {bp["wr_data"][i]}, True) for i in bits]
                if sum(got) >= len(bits) - 4:
                    links += sum(got)
                    fails += len(got) - sum(got)
                    used.add(src)
                    if bpo:
                        br_take(cfg, src, ("bf", "bn")[par])
                    init[src] = [(j_ >> (1 + par)) & 1 for j_ in range(n_init)]
                    ipads[1 + par] = src
                    dmiss += len(got) - sum(got)
                    break
                _undo(cfg, before)
            else:
                fails += len(bits)
                dmiss += len(bits)
        if low:   # from any other inputs: only the select pads need init roles
            oth = _rot([x for x in pads_near(arr, y1, ("A_O", "B_O"), sr_avoid(cfg)) if x not in used], bias + k)
            if not oth and n_tog < togs[0]:
                oth = [pa]
            bsel[0] += 1
            for i in sorted(low):
                srcs = [oth[(i + j_) % len(oth)] for j_ in range(len(oth))] if oth else []
                src = next((x for x in srcs[:4] + [ipads[1 + i % 2]] if x is not None
                            and route_to(cfg, mem_src(cfg, x), {bp["wr_data"][i]}, True)), None)
                links += src is not None
                fails += src is None
                dmiss += src is None
                bsel[1] += src in srcs
            bsel[2] += len(low)
        if we_pad:
            we_c = pads
            if opt("rfinit") >= 2:   # a RegFile write address pad last: its role all 1 writes 2 words only
                rfw = {q for w in rf_wsrc for q in w}
                we_c = [s_ for s_ in pads if s_ not in rfw] + [s_ for s_ in pads if s_ in rfw]
            src = next((s_ for s_ in we_c if s_ not in used
                        and route_to(cfg, mem_src(cfg, s_), {bp["wr_data"][20]}, True)), None)
            if src is not None:
                links += 1
                init[src] = [1] * n_init   # write enable on through the init vectors
            else:
                fails += 1
                dmiss += 1
        if dyn is not None:
            c_n = bp["C"][dyn]
            if held_bit(cfg, _rot(sorted(init), bias), c_n, cval[dyn], helpers_t, bias + k):
                cdyn[0] += 1
            elif not (route_const(cfg, 1, [c_n], near, bias + k) if cval[dyn] else gnd(c_n)):
                fails += 1
                cfail += 1
            cdyn[1] += 1
        if MEM_INIT and (cfg.sr_pad is not None or (OPTS and lutmodes.free_pad(bias))):
            cfg.mem_init.update(init)   # combpad: the init values without a reset pad
            if n_init == MEM_INIT_N and not bpo and tri is None:   # brproto=1: the role pads keep their init values
                bram_init.append(ipads)
            if mi2:   # the pulse after the last init write; with C5 one vector later
                late = int(bool(opt("memq")) and getattr(arr, "wq", False))   # memq=1: the writes one vector later
                cfg.mem_rst_at = max(getattr(cfg, "mem_rst_at", 0), n_init - 1 + cval[5] + late)
        cfg.g.max_pop = cap
    rf_miss = rf_init_roles(cfg, rf_wsrc, bram_init) if opt("rfinit") and MEM_INIT and cfg.sr_pad is not None \
        else None
    cfg.pinned = cfg.sel.since(sel0) if (rf or br) else set(dir_pins)   # RegFile / BRAM routes: never moved
    if OPTS:   # --opt carry / en: the X stoppers pinned, the EN helper LUT (leaves the chains)
        lutmodes.after_pins(cfg, bias, fails + cfail)   # T4's cfail: C bits at GND against the plan
    if opt("chainvar"):   # observe.py: chain variety per config
        from fabtest.patterns.config import observe
        l2, f2 = observe.chain_block(cfg, bias)
        links, fails = links + l2, fails + f2
    for y in () if opt("chainvar") else sorted({t[1] for t in arr.lut_tiles}):
        row = sorted((t for t in arr.lut_tiles if t[1] == y), key=lambda t: -t[0])
        order = [(t, sc.LUTS[(k + bias) % 8]) for t in row for k in range(8)
                 if sc.LUTS[(k + bias) % 8] not in cfg.lut_const.get(t, {})]
        n = len(order)
        segs = [order[i * n // CHAINS:(i + 1) * n // CHAINS] for i in range(CHAINS)]
        # chain ends: a pad output of the row's W_IO each (fabric), else any observed net
        pads = pindir.end_pads(cfg, y, ("A_I_top", "B_I_top", "A_T_top", "B_T_top")) \
            if arr.fabric else []
        for si, seg in enumerate(segs):
            if not seg:   # a row with fewer free LUTs than CHAINS: no chain here
                continue
            for (ta, xa), (tb, xb) in zip(seg, seg[1:]):
                pins = {arr.canon(tb, f"L{xb}_I{j}") for j in link_pins(cfg, tb, xb)}
                if route_to(cfg, arr.canon(ta, f"L{xa}_O"), pins):
                    links += 1
                else:
                    fails += 1
            end = arr.canon(seg[-1][0], f"L{seg[-1][1]}_O")
            ok = route_to(cfg, end, {pads[si % len(pads)]}) if pads and CHAINS > 1 else route_net(cfg, end)
            if not ok and pads and CHAINS > 1:   # the pad is taken (more chains than pads): any
                ok = route_net(cfg, end)         # observed net, else the whole chain is unobserved
            if not ok:
                fails += 1
    n_const = sum(len(c) for c in cfg.lut_const.values())
    rep = {"links": links, "fails": fails, "const_luts": n_const}
    if mi2 and br:   # silent degradations of the BlockRAM pinning, logged (configs.json log)
        rep.update(bram_cfail=cfail, bram_dmiss=dmiss, rst_at=getattr(cfg, "mem_rst_at", None))
    if rffix:
        rep["rf_fails"] = fails_rf
    if rf_miss is not None:
        rep["rf_init_miss"] = rf_miss
    if rfp and rf:
        rep["rf_proto"] = [pstat[0], pstat[1], len(rf)]   # address bits on pads (of 2 per RegFile), W_en pads
    if brp and br:
        rep["br_proto"] = [bstat[0], bstat[1], len(br)]   # BlockRAMs on the protocol, address bits on pads
    if any(togs):
        rep["br_tog"] = togs
    if opt("brsel"):
        rep["br_sel"] = bsel
    if cdyn[1]:
        rep["br_c"] = cdyn
    if cfg.sr_pad is not None:   # after the chains: the reset tree takes what they leave
        rep["sr_tiles"], rep["sr_fails"] = sr_tree(cfg)
    if cfg.__dict__.get("pin_drv") is not None:
        rep["pin_out"], rep["pin_miss"] = len(cfg.pin_drv), cfg.pin_miss
    if OPTS:   # --opt comb / combcfg / en: LUT modes, the EN tree (lutmodes)
        rep.update(lutmodes.after_chains(cfg, bias))
    return rep


def _grade(arr, sels: dict, **kw) -> dict:
    """fabric.grade, or with --opt fgrade=1 the grade with the memory reads (fgrade.grade)."""
    if opt("fgrade"):
        from fabtest.patterns.config import fgrade
        return fgrade.grade(arr, sels, **kw)
    return fabric.grade(arr, sels, **kw)


_GRADE_CODE = None


def _grade_cache(arr, sels: dict):
    """Cache file of a whole-config grade (build/cache/grades): keyed by the code the grade
    depends on (stimuli's code hash, fgrade.py, this file), the fabric model, --opt fgrade and
    wioreg (arr.wq: a config of an earlier pass grades differently in a pass that has it) and
    the config as configs.json stores it. FABTEST_GRADE_CACHE=0: no cache; =check: every hit
    is graded again and compared (a mismatch stops). None when the config cannot be keyed."""
    mode = os.environ.get("FABTEST_GRADE_CACHE", "1")
    if mode == "0":
        return None, mode
    global _GRADE_CODE
    import hashlib
    import json
    from pathlib import Path
    from fabtest.paths import BUILD
    from fabtest.sim import stimuli
    if _GRADE_CODE is None:
        here = Path(__file__).resolve().parent
        h = hashlib.sha1(stimuli._code_hash().encode())
        for f in (here / "fgrade.py", Path(__file__).resolve()):
            h.update(f.read_bytes())
        _GRADE_CODE = h.hexdigest()
    try:
        cfg = json.dumps({arr.tn(t): s for t, s in sels.items() if s}, sort_keys=True)
    except (TypeError, ValueError):
        return None, mode   # a value JSON does not take (a set): graded every time
    wq = int(bool(getattr(arr, "wq", False)))   # --opt wioreg: the pass's, not the config's marker
    key = hashlib.sha1(f"{_GRADE_CODE}:{stimuli._fabric_key(arr)}:{int(bool(opt('fgrade')))}:{wq}:".encode()
                       + cfg.encode()).hexdigest()
    return BUILD / "cache" / "grades" / f"{key}.pkl", mode


def grade_as_driven(arr, sels: dict, **kw) -> dict:
    """fabric.grade of a config (selects per tile) with the border inputs as its own vectors
    drive them (stimuli.config_vectors: the reset pulse, the "__ini" init values, "__vec") instead of
    the fabric's shared vectors; arr.invec is restored after. A config with neither marker
    is graded as it is. A whole-config grade (no only=) is cached (_grade_cache): route, tail
    and route --extend grade the same configs again."""
    if kw:
        return _grade_as_driven(arr, sels, **kw)
    import pickle
    cache, mode = _grade_cache(arr, sels)
    if cache is not None and cache.exists():
        try:
            with cache.open("rb") as fh:
                got = pickle.load(fh)
        except Exception:   # unreadable (a half-written file): graded again
            got = None
        if got is not None:
            if mode == "check" and got != _grade_as_driven(arr, sels):
                raise SystemExit(f"fabtest: cached grade {cache.name} differs from a new grade")
            return got
    shown = _grade_as_driven(arr, sels)
    if cache is not None:
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_suffix(f".tmp{os.getpid()}")
        with tmp.open("wb") as fh:
            pickle.dump(shown, fh, protocol=pickle.HIGHEST_PROTOCOL)
        tmp.replace(cache)
    return shown


def _grade_as_driven(arr, sels: dict, **kw) -> dict:
    io = getattr(arr, "io_tiles", ())
    if not any("__rst" in sels.get(t, {}) or "__ini" in sels.get(t, {}) or "__vec" in sels.get(t, {}) for t in io):
        return _grade(arr, sels, **kw)
    from fabtest.sim import stimuli
    vecs = stimuli.config_vectors(arr, None, None, sels)
    patch = {}
    for j, n in enumerate(arr.border_in):
        v = sum(((vecs[s] >> j) & 1) << s for s in range(arr.NS))
        if v != arr.invec[n]:
            patch[n] = v
    keep = {n: arr.invec[n] for n in patch}
    arr.invec.update(patch)
    try:
        return _grade(arr, sels, **kw)
    finally:
        arr.invec.update(keep)


def launched(arr, sels: dict, shown: dict) -> dict:
    """The part of a grade that also holds in an at-speed burst (--opt launch=1): the muxes whose
    output depends on a flop (LUT flop, W_IO input flop, memory read) without crossing another
    one. A net fed by pads and constants only switches when the inputs are set, before the first
    clock at speed."""
    from fabtest.sim import stimuli
    sels_, _order, luts = stimuli.config_setup(arr, {"configs": [{arr.tn(t): s for t, s in sels.items()}]}, 0)
    fast: set = set()
    for n, op, a in arr.ops(sels_, luts):   # in topological order
        if op == "l" and a[1] in (0, 0xFFFF):   # a constant LUT
            continue
        if op in ("q", "r", "Q") or any(p in fast for p in fabric._deps(op, a)):
            fast.add(n)
    return {key: items for key, items in shown.items() if arr.canon(key[0], arr.MT(key[0])[key[1]].net) in fast}


def _take(open_work: dict, key, items, seen: dict) -> int:
    """Items of open_work[key] a config shows: closed (removed), the count returned. With
    --opt reopen=N (N > 1) an item is closed by the N-th config that shows it, and every
    showing of a still-open item counts (seen: shows so far per (key, item))."""
    n = int(opt("reopen"))
    if n <= 1:
        b = len(open_work[key])
        open_work[key] -= items
        return b - len(open_work[key])
    got = 0
    for it in items & open_work[key]:
        seen[(key, it)] += 1
        got += 1
        if seen[(key, it)] >= n:
            open_work[key].discard(it)
    return got


def route_state(arr: fabric.Array, hist: dict) -> dict:
    """The search state route_all needs to go on after its configs (JSON): the per-mux
    count of configs that left the mux's open codes unshown."""
    return {"hist": {f"{arr.tn(t)}|{o}": v for (t, o), v in sorted(hist.items()) if v}}


# bias step of a retry after a config without gain: 1 mod 1152 (tail.PICK_STEP, a neutral
# replicate), so the retry is the next config's kind (carry, EN, m8, ..) with other rotations than
# the next config's; 1153 is prime, so P retries meet every kind of a period P. (With the same bias
# every retry was the same kind, and one kind with nothing left to show ended the route.)
RETRY_STEP = 1153
KIND_OPTS = ("carry", "en", "m8", "passreg", "dspmode", "combcfg", "srmix")   # every P-th config


def route_all(arr: fabric.Array, max_configs: int = 40, verbose: bool = True,
              hist0: dict | None = None, prior: list | None = None, seed=None, idx0: int = 0,
              checkpoint=None, state0: dict | None = None):
    """prior: configs already chosen (selects per tile name): their shown items
    are removed first and the new configs only add to them (--extend). idx0: index
    of the first new config (fill decorrelation, frame order). state0: the search state
    after the prior configs, as a checkpoint gave it: with it an extended run goes on as
    the run it extends would have (REVIEW R4; run state of the observe.py options, such
    as novel, is not kept). checkpoint(configs, log, total, left, state): after every
    config kept."""
    if state0:
        tn = {arr.tn(t): t for t in arr.tiles}
        hist0 = {(tn[k.split("|")[0]], k.split("|")[1]): v for k, v in state0.get("hist", {}).items()}
    g = Graph(arr)
    if loop_edges_on():   # observe.py: loop-only edges of the BEL ops (REVIEW 1.5)
        from fabtest.patterns.config import observe
        observe.loop_edges(g)
    reach = g.reachable()
    open_work = {(t, o, k): fabric.work_items_m(MM((t, o)), k) for t, o in g.ids if (t, o) in reach
                 for k in range(MM((t, o)).fan_in) if not g.forbidden((t, o), k)}
    total = sum(len(v) for v in open_work.values())
    hist: dict = defaultdict(int, hist0 or {})
    seen: dict = defaultdict(int)   # --opt reopen: configs that showed each open item so far
    for cfg in prior or ():
        sels = {t: dict(cfg[arr.tn(t)]) for t in arr.tiles}
        shown = grade_as_driven(arr, sels)
        for key, items in (launched(arr, sels, shown) if int(opt("launch")) else shown).items():
            if key in open_work:
                _take(open_work, key, items, seen)
    if prior and verbose:
        print(f"  {len(prior)} prior configs: {sum(len(v) for v in open_work.values())} of {total} items open",
              flush=True)
    configs, log, stall = [], [], 0
    TIMES.clear()
    # configs in a row without gain that end the route: 3, or a whole period of the config
    # kinds (every P-th config a carry, EN, m8, .. config), so that each kind has had its try
    stall_max = max([3] + [int(opt(k)) for k in KIND_OPTS])

    def state() -> dict:   # (stall is 0 at every checkpoint; the n-detect counts follow from prior)
        return route_state(arr, hist)

    def commit(sels, shown, used, last_seed, rlog, scores, times, t0) -> bool:
        """A built config's items, counts and log entry (kept when it shows an open item)."""
        for t, o in g.ids:
            k = sels[t].get(o, 0) if arr.MT(t)[o].model != "direct" else 0
            key = (t, o, k)
            if open_work.get(key) and not (open_work[key] & shown.get(key, set())):
                hist[(t, o)] += 1
        gained = 0
        for key, items in (launched(arr, sels, shown) if int(opt("launch")) else shown).items():
            if key in open_work:
                gained += _take(open_work, key, items, seen)
        left = sum(len(v) for v in open_work.values())
        TIMES.append({"index": idx0 + len(configs), "kept": gained > 0, "seconds": round(time.time() - t0, 2),
                      **{k: round(v, 2) for k, v in times.items()}})
        if verbose:
            print(f"  config {len(configs):2d}: +{gained} items, {left} of {total} open "
                  f"({time.time() - t0:.0f} s)", flush=True)
        if gained == 0 and not int(opt("keep")):
            return False
        if opt("novel") or opt("fillnovel"):   # observe.py: the kept config's observed codes
            from fabtest.patterns.config import observe
            observe.novel_commit(g, used)
        configs.append({arr.tn(t): s for t, s in sels.items()})
        log.append({"gain": gained, "open": left, **({"backbone": last_seed} if last_seed else {}),
                    **({"rlog": rlog} if opt("rlog") else {}),
                    **({"bestof": scores} if scores is not None else {})})
        return True

    # lost: configs without gain that the next bias goes past: all of the batches', those since the
    # last kept config of the sequential router (a batch has tried the biases after a lost one)
    nbatch, lost, retry = max(1, int(opt("batch", 1))), 0, 0
    while len(configs) < max_configs and (any(open_work.values()) or int(opt("keep"))):
        t0 = time.time()
        n = min(nbatch, max_configs - len(configs) - int(opt("batchtail")))
        if n > 1:
            from fabtest.patterns.config import batch
            b0, kept0 = idx0 + len(configs) + RETRY_STEP * lost, len(configs)
            for r in batch.build(g, arr, open_work, hist, range(b0, b0 + n), seed):
                if commit(*r, t0):
                    stall = 0
                else:
                    stall, lost = stall + 1, lost + 1
            if checkpoint is not None and len(configs) > kept0:
                checkpoint(configs, log, total, log[-1]["open"], state())
            if stall >= stall_max:
                break
            continue
        _PHASE.clear()
        scores = None
        b = idx0 + len(configs) + RETRY_STEP * (lost + retry)
        if int(opt("bestof")) > 1:   # observe.py: the best of K candidates
            from fabtest.patterns.config import observe
            sels, shown, scores = observe.best_of(g, arr, open_work, hist, b, seed, int(opt("bestof")))
        else:
            sels = build_config(g, open_work, hist, b, seed)
            tp = time.perf_counter()
            shown = grade_as_driven(arr, sels)   # the reset pulse, the BlockRAM init values
            _phase("grade", tp)
        if not commit(sels, shown, getattr(g, "last_used", None), getattr(g, "last_seed", None),
                      getattr(g, "last_rlog", None), scores, _PHASE, t0):
            stall, retry = stall + 1, retry + 1
            if stall >= stall_max:
                break
            continue
        stall = retry = 0
        if checkpoint is not None:
            checkpoint(configs, log, total, log[-1]["open"], state())
    return configs, open_work, total, log, hist
