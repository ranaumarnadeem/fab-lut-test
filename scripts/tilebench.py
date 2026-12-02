#!/usr/bin/env python3
"""Standalone tile testbenches (fabtest round 2, Stage 0b): the per-tile coverage ceiling.

A window is a set of instances of the flat fabric netlist (one RegFile tile, two RAM_IO
tiles with their BlockRAM, one DSP supertile), written as its own small generic-gate
netlist and run by the fastsim kernel through its Python API:

  - every net that enters the window (neighbour wires, FrameData, FrameStrobe, clocks) is an
    input port, driven directly by the stimulus;
  - every net the rest of the fabric reads (or a top output port) is an output port,
    observed directly at every sample: the best case the fabric could ever deliver;
  - the config latches are loaded through the window's own FrameData / FrameStrobe nets, so
    a mini-config is a set of mux codes of the tile model (plus BEL config bits);
  - xin=True adds an X injector per input (value port I<k>, flag port X<k>), for the replay
    of a routed config whose model values at the tile border are three-valued.

Nothing here changes the router, the model or the kernel; the window keeps the flat net
numbering through Win.new (flat bit -> window bit) and faults are (flat bit, polarity).
The model side (Plan) is a small in-tile router: it pins BEL-pin muxes to a chosen input,
drives each pin from a border input through the jump muxes, makes the BEL outputs visible
at a window output and fills the other muxes at random.
"""
from __future__ import annotations

import hashlib
import json
import random
import re
from collections import defaultdict
from pathlib import Path

import numpy as np

from fabtest import pipeline
from fabtest import spec as sp
from fabtest.sim.fastsim import fastsim

MUX_SRC = re.compile(r"models_pack\.v:(46|47|48|57)\.")   # cus_mux41 B0 / B1 / X, cus_mux21 X
TNAME = {0: "$_AND_", 1: "$_OR_", 2: "$_NOT_", 3: "$_BUF_", 4: "$_DLATCH_P_", 5: "$_DFFE_PP_"}
LATCH, DFF = 4, 5


class Ctx:
    """The flat netlist, the spec and the fabric model of a work dir."""

    def __init__(self, work: Path | str):
        self.work = Path(work)
        self.spec = sp.load(self.work)
        self.ff = pipeline.model(self.spec)
        self.nl = nl = fastsim.Netlist(self.work.name, path=self.work / "synth" / "netlist.json")
        self.cells_of: dict[str, list[int]] = defaultdict(list)
        for i, n in enumerate(nl.cell_names):
            self.cells_of[n.split(".", 1)[0]].append(i)
        self.drv = np.full(nl.n_nets, -1, dtype=np.int64)
        for net, cell in nl.driver.items():
            self.drv[net] = cell
        self.names_of: dict[int, list[str]] = defaultdict(list)
        for name, b in nl.net_bit.items():
            self.names_of[int(b)].append(name)
        self.top_out = {int(b) for b in nl.port_bits.values() if self.drv[b] >= 0}
        self.const_name = {int(v): k for k, v in nl.consts.items()}
        self._src: dict[str, dict] = {}

    def src(self, cell: int) -> str:
        """The src attribute of a flat cell, from its tile type's synth JSON."""
        name = self.nl.cell_names[cell]
        inst, local = name.split(".", 1)
        m = re.match(r"Tile_X\d+Y\d+_(\w+)$", inst)
        typ = m.group(1) if m else None
        if typ is None:
            return ""
        if typ not in self._src:
            p = self.work / "synth" / "tiles" / f"{typ}.json"
            d = json.loads(p.read_text())["modules"][typ]["cells"] if p.exists() else {}
            self._src[typ] = {k: v.get("attributes", {}).get("src", "") for k, v in d.items()}
        return self._src[typ].get(local, "")

    def readers(self, net: int) -> np.ndarray:
        return self.nl.rd_idx[self.nl.rd_off[net]:self.nl.rd_off[net + 1]]

    def bit(self, *names: str) -> int | None:
        for n in names:
            b = self.nl.net_bit.get(n)
            if b is not None:
                return int(b)
        return None


class WTile:
    """One model tile of a window: coordinates, type, name prefixes in the flat netlist."""

    def __init__(self, ctx: Ctx, t: tuple[int, int]):
        self.t, self.typ = t, ctx.ff.types[t]
        self.gt = ctx.ff.gen[self.typ]
        sup = None
        for sname, sv in ctx.spec.supertiles.items():
            for ent in sv["map"]:
                if self.typ in json.dumps(ent):
                    sup = sname
        if sup is None:
            self.inst = f"Tile_X{t[0] + 1}Y{t[1]}_{self.typ}"
            self.pfx = [f"{self.inst}."]
        else:   # sub-tile of a supertile: find the instance that holds it
            for dy in range(0, 4):
                inst = f"Tile_X{t[0] + 1}Y{t[1] - dy}_{sup}"
                sub = f"{inst}.Tile_X0Y{dy}_{self.typ}."
                if inst in ctx.cells_of and any(n.startswith(sub) for n in
                                                (ctx.nl.cell_names[c] for c in ctx.cells_of[inst][:20000])):
                    self.inst = inst
                    self.pfx = [sub, f"{inst}.Tile_X0Y{dy}_"]
                    break
            else:
                raise SystemExit(f"tilebench: no supertile instance for {t} {self.typ}")
        self.sm = f"{self.pfx[0]}Inst_{self.typ}_switch_matrix."

    def bit(self, ctx: Ctx, net: str, port: str | None = None, bel: str = "") -> int | None:
        """Flat bit of tile net `net` (switch-matrix port name `port`, BEL pin `bel`)."""
        cand = [p + net for p in self.pfx]
        if port:
            cand.append(self.sm + port)
        if "[" not in net:
            cand.append(self.sm + net)
        if bel:   # Inst_X.PIN<k>: the BEL's own port name PIN[k] or PIN
            cand += [self.pfx[0] + re.sub(r"(\d+)$", r"[\1]", bel), self.pfx[0] + bel,
                     self.pfx[0] + re.sub(r"0$", "", bel)]
        return ctx.bit(*cand)


class Win:
    def __init__(self, ctx: Ctx, tiles: list[tuple[int, int]], extra: list[str], tag: str, out: Path,
                 xin: bool = False):
        self.ctx, self.tag, self.xin = ctx, tag, xin
        nl = ctx.nl
        self.tiles = {t: WTile(ctx, t) for t in tiles}
        self.insts = sorted({w.inst for w in self.tiles.values()} | set(extra))
        cells = sorted(c for i in self.insts for c in ctx.cells_of[i])
        self.cells = cells
        inset = np.zeros(nl.n_cells, dtype=bool)
        inset[cells] = True
        self.inset = inset
        consts = set(ctx.const_name)
        driven = {int(nl.out[c]) for c in cells}
        read = set()
        for c in cells:
            for arr in (nl.a, nl.b, nl.c):
                x = int(arr[c])
                if x >= 0:
                    read.add(x)
        # the fabric's X sources (XSRC: never driven by a stimulus) stay X
        self.xsrc = {n for n in read if n not in driven and any(x.startswith("XSRC") for x in ctx.names_of[n])}
        self.inputs = sorted(n for n in read if n not in driven and n not in consts and n not in self.xsrc)
        self.outputs = sorted(n for n in driven if n in ctx.top_out or
                              any(not inset[int(c)] for c in ctx.readers(n)))
        self.outset = set(self.outputs)
        nets = sorted((driven | read) - consts - self.xsrc)
        self.new = {n: k + 2 for k, n in enumerate(nets)}
        nxt = len(nets) + 2
        mod = {"attributes": {"top": 1}, "ports": {}, "cells": {}, "netnames": {}}

        def sig(x: int):
            return ctx.const_name[x] if x in consts else "x" if x in self.xsrc else self.new[x]
        pins = fastsim.PINS
        for c in cells:
            t = TNAME[int(nl.type[c])]
            conn, dirs = {}, {}
            for pn, arr in zip(pins[t], (nl.a, nl.b, nl.c)):
                if pn:
                    conn[pn] = [sig(int(arr[c]))]
                    dirs[pn] = "input"
            o = fastsim.OUTPIN.get(t, "Y")
            conn[o] = [self.new[int(nl.out[c])]]
            dirs[o] = "output"
            mod["cells"][nl.cell_names[c]] = {"type": t, "port_directions": dirs, "connections": conn}
        self.in_port, self.x_port = {}, {}
        for k, n in enumerate(self.inputs):
            if not xin:
                mod["ports"][f"I{k}"] = {"direction": "input", "bits": [self.new[n]]}
                self.in_port[n] = f"I{k}"
                continue
            v, xf, nx, a1, a2 = nxt, nxt + 1, nxt + 2, nxt + 3, nxt + 4
            nxt += 5
            mod["ports"][f"I{k}"] = {"direction": "input", "bits": [v]}
            mod["ports"][f"X{k}"] = {"direction": "input", "bits": [xf]}
            self.in_port[n], self.x_port[n] = f"I{k}", f"X{k}"
            d2 = {"A": "input", "B": "input", "Y": "output"}
            mod["cells"][f"xin.{k}.n"] = {"type": "$_NOT_", "port_directions": {"A": "input", "Y": "output"},
                                          "connections": {"A": [xf], "Y": [nx]}}
            mod["cells"][f"xin.{k}.a"] = {"type": "$_AND_", "port_directions": d2,
                                          "connections": {"A": [v], "B": [nx], "Y": [a1]}}
            mod["cells"][f"xin.{k}.x"] = {"type": "$_AND_", "port_directions": d2,
                                          "connections": {"A": ["x"], "B": [xf], "Y": [a2]}}
            mod["cells"][f"xin.{k}.o"] = {"type": "$_OR_", "port_directions": d2,
                                          "connections": {"A": [a1], "B": [a2], "Y": [self.new[n]]}}
        self.out_port = {}
        for k, n in enumerate(self.outputs):
            mod["ports"][f"O{k}"] = {"direction": "output", "bits": [self.new[n]]}
            self.out_port[n] = f"O{k}"
        for b in range(2, nxt):
            mod["netnames"][f"n{b}"] = {"bits": [b]}
        text = json.dumps({"modules": {"win": mod}})
        out.mkdir(parents=True, exist_ok=True)
        self.path = out / f"{tag}{'_x' if xin else ''}.json"
        if not self.path.exists() or hashlib.sha1(self.path.read_bytes()).hexdigest() != \
                hashlib.sha1(text.encode()).hexdigest():
            self.path.write_text(text)
        self.wnl = fastsim.Netlist(tag, path=self.path)
        self.in_names = [self.in_port[n] for n in self.inputs] + [self.x_port[n] for n in self.inputs if xin]
        self.col = {n: k for k, n in enumerate(self.inputs)}
        self.out_names = [self.out_port[n] for n in self.outputs]
        # clocks: the window inputs that reach a flop clock through buffers
        self.clocks = set()
        for c in cells:
            if nl.type[c] != DFF:
                continue
            n = int(nl.a[c])
            while n not in self.col and ctx.drv[n] >= 0 and nl.type[ctx.drv[n]] in (2, 3) and inset[ctx.drv[n]]:
                n = int(nl.a[ctx.drv[n]])
            if n in self.col:
                self.clocks.add(n)
        # config: (tile, frame) -> strobe bit, (tile, k) -> FrameData bit
        self.strobe, self.fdata = {}, {}
        for t, w in self.tiles.items():
            for f in range(ctx.ff.frames):
                b = ctx.bit(*[p + f"FrameStrobe{o}[{f}]" for o in ("", "_O") for p in w.pfx])
                if b is not None:
                    self.strobe[(t, f)] = b
            for k in range(ctx.ff.frame_bits):
                b = ctx.bit(*[p + f"FrameData[{k}]" for p in w.pfx])
                if b is not None:
                    self.fdata[(t, k)] = b
        self._model()

    # ------------------------------------------------------------ model side

    def _model(self) -> None:
        ctx, ff = self.ctx, self.ctx.ff
        self.muxes, self.netdrv, self.fwd = {}, {}, defaultdict(list)
        self.readers_m = defaultdict(list)
        self.net_bit: dict[str, int] = {}     # canon model net -> flat bit
        self.unresolved = []
        nl = ctx.nl
        latch = {(int(nl.a[c]), int(nl.b[c])): c for c in self.cells if nl.type[c] == LATCH}
        self.sel_bit: dict = {}   # (tile, mux, i) -> flat bit of select S<i> (the config latch output)

        def root(t, m) -> int | None:
            """Output bit of a mux, by structure: its last select bit is read by the final
            2:1 stage only (AND with the select, OR)."""
            for i, s in enumerate(m.sel):
                c = latch.get((self.strobe.get((t, s.frame)), self.fdata.get((t, s.frame_data))))
                if c is not None:
                    self.sel_bit[(t, m.out, i)] = int(nl.out[c])
            q = self.sel_bit.get((t, m.out, len(m.sel) - 1))
            if q is None:
                return None
            ands = [int(c) for c in ctx.readers(q) if nl.type[c] == 0 and self.inset[int(c)]]
            if len(ands) != 1:
                return None
            ors = [int(c) for c in ctx.readers(int(nl.out[ands[0]])) if nl.type[c] == 1]
            return int(nl.out[ors[0]]) if len(ors) == 1 else None
        for t, w in self.tiles.items():
            for o, m in w.gt.muxes.items():
                net = ff.canon(t, m.net)
                b = root(t, m) if m.model != "direct" else None
                if b is None:
                    b = w.bit(ctx, m.net, m.out, m.bel)
                if b is None:
                    self.unresolved.append((t, o))
                else:
                    self.net_bit[net] = b
                if m.model == "direct":
                    s = m.inputs[0]
                    if s.kind != "const":
                        self.netdrv[net] = ("pass", ff.canon(t, s.net))
                        self.fwd[ff.canon(t, s.net)].append(net)
                    continue
                self.muxes[(t, o)] = m
                self.netdrv[net] = ("mux", t, o)
                for k, s in enumerate(m.inputs):
                    if s.kind != "const":
                        self.readers_m[ff.canon(t, s.net)].append(((t, o), k))
            for o, i in w.gt.passes.items():
                self.netdrv[ff.canon(t, o)] = ("pass", ff.canon(t, i))
                self.fwd[ff.canon(t, i)].append(ff.canon(t, o))
                b = w.bit(ctx, o)
                if b is not None:
                    self.net_bit[ff.canon(t, o)] = b
            for n in w.gt.bel_out:
                self.netdrv.setdefault(ff.canon(t, n), ("bel",))
                b = w.bit(ctx, n, None, w.gt.bel_out[n])
                if b is not None:
                    self.net_bit[ff.canon(t, n)] = b
            for n in sorted(w.gt.tile_inputs):
                c = ff.canon(t, n)
                b = w.bit(ctx, n)
                if b is not None and c not in self.net_bit:
                    self.net_bit[c] = b
        for _ in range(4):   # a direct wire or pass-through is the same flat net as its source
            for net, d in self.netdrv.items():
                if d[0] == "pass" and net not in self.net_bit and d[1] in self.net_bit:
                    self.net_bit[net] = self.net_bit[d[1]]
                elif d[0] == "pass" and d[1] not in self.net_bit and net in self.net_bit:
                    self.net_bit[d[1]] = self.net_bit[net]
        # border inputs of the model: read in the window, not driven in it
        self.border = {n: b for n, b in self.net_bit.items() if n not in self.netdrv and b in self.col}

    def observable(self, net: str) -> bool:
        return self.net_bit.get(net) in self.outset

    # ------------------------------------------------------------ faults

    def sm_faults(self) -> list[int]:
        """Flat bits of the nets a cus_mux cell of the window's tiles drives (the census's
        switch-matrix kinds: the switch-matrix muxes and the InPass / OutPass 2:1 muxes)."""
        nl = self.ctx.nl
        return sorted(int(nl.out[c]) for c in self.cells if MUX_SRC.search(self.ctx.src(c)))

    def owners(self) -> dict[int, tuple]:
        """Flat bit of every switch-matrix net -> (tile, mux, role): role "out" (the mux
        output) or "int" (a net inside its tree). The InPass / OutPass muxes: (tile,
        "pass:<output net>", role)."""
        ctx, nl = self.ctx, self.ctx.nl
        sm = set(self.sm_faults())
        roots = {}
        for (t, o), m in self.muxes.items():
            b = self.net_bit.get(ctx.ff.canon(t, m.net))
            if b is not None:
                roots[b] = (t, o)
        own: dict[int, tuple] = {}

        def walk(root: int, who: tuple) -> None:
            stack = [root]
            while stack:
                n = stack.pop()
                if n in own or n not in sm:
                    continue
                own[n] = (*who, "out" if n == root else "int")
                c = int(ctx.drv[n])
                for arr in (nl.a, nl.b):
                    x = int(arr[c])
                    if x >= 0 and x in sm and x not in roots:
                        stack.append(x)
        for b, who in roots.items():
            walk(b, who)
        rest = [n for n in sm if n not in own]
        tile_of_inst = {w.inst: t for t, w in self.tiles.items()}
        for n in rest:   # roots of the other trees: not read by another unowned mux cell
            if any(MUX_SRC.search(ctx.src(int(c))) and int(nl.out[c]) not in own and self.inset[int(c)]
                   for c in ctx.readers(n)):
                continue
            name = min(ctx.names_of[n], key=len)
            inst = nl.cell_names[int(ctx.drv[n])].split(".", 1)[0]
            walk(n, (tile_of_inst.get(inst), "pass:" + name.split(".", 1)[-1]))
        return own

    # ------------------------------------------------------------ stimulus

    def builder(self) -> "SB":
        return SB(self)

    def words(self, t, sels: dict, bel_bits=()) -> list[int]:
        gt = self.tiles[t].gt
        cfg = gt.config_word(sels)
        for b in bel_bits:
            cfg[b] = 1
        return gt.frame_words(cfg)

    def run(self, stims: list, bits: list[tuple[int, int]], jobs: int = 4) -> np.ndarray:
        """Status letters [fault, stimulus] of the faults (flat bit, polarity)."""
        faults = [{"net": f"n{self.new[b]}", "polarity": p} for b, p in bits]
        cfgs, res = fastsim.run_faults(self.tag, stims, faults, jobs=jobs, nl=self.wnl, quiet=True)
        return np.array([[r[c] for c in cfgs] for r in res], dtype="U1").reshape(len(bits), len(cfgs))

    def gold(self, stim) -> list[str]:
        return fastsim.outputs(self.wnl, stim)


class SB:
    """Rows of one stimulus: set inputs by flat bit, step, clock."""

    def __init__(self, win: Win):
        self.win = win
        self.n = len(win.inputs)
        self.cur = np.zeros(len(win.in_names), dtype=np.uint8)
        self.rows, self.sample = [], []

    def set(self, bit: int, val: int) -> None:
        k = self.win.col[bit]
        if val == 2:
            if not self.win.xin:
                raise ValueError("X input without xin")
            self.cur[self.n + k] = 1
        else:
            self.cur[k] = val
            if self.win.xin:
                self.cur[self.n + k] = 0

    def step(self, sample: int = 0) -> None:
        self.rows.append(self.cur.copy())
        self.sample.append(sample)

    def clk(self, v: int) -> None:
        for n in self.win.clocks:
            self.cur[self.win.col[n]] = v

    def cycle(self, sample: int = 1) -> None:
        """Inputs as set, clock up, clock down and sample."""
        self.step()
        self.clk(1)
        self.step()
        self.clk(0)
        self.step(sample)

    def load(self, words: dict) -> None:
        """Config write: words: tile -> frame words (Win.words)."""
        win = self.win
        nf = max(len(w) for w in words.values())
        for f in range(nf):
            for t, w in words.items():
                for k in range(win.ctx.ff.frame_bits):
                    b = win.fdata.get((t, k))
                    if b is not None:
                        self.set(b, ((w[f] if f < len(w) else 0) >> k) & 1)
            self.step()
            st = {win.strobe[(t, f)] for t in words if (t, f) in win.strobe}
            for b in st:
                self.set(b, 1)
            self.step()
            for b in st:
                self.set(b, 0)
            self.step()

    def stim(self, name: str):
        return fastsim.Stim(name, self.win.in_names, np.array(self.rows), np.array(self.sample, dtype=np.uint8),
                            self.win.out_names, None)


class Plan:
    """One mini-config under construction: mux codes, and which signal each border input
    carries (the stimulus gives the signals their values)."""

    def __init__(self, win: Win):
        self.win, self.ff = win, win.ctx.ff
        self.sel: dict = {}      # (tile, mux) -> code
        self.sig: dict = {}      # model net -> signal on it (harness paths)
        self.insig: dict = {}    # border model net -> signal
        self.fail: list = []
        self.prefer: set = set()  # ((tile, mux), code) a feeder mux takes first (not yet shown)

    def drive(self, net: str, sig: str, rot: int = 0, depth: int = 0) -> bool:
        win = self.win
        if net in self.sig:
            return self.sig[net] == sig
        d = win.netdrv.get(net)
        if d is None:
            if net not in win.border:
                return False
            self.sig[net] = self.insig[net] = sig
            return True
        if d[0] == "pass":
            if self.drive(d[1], sig, rot, depth):
                self.sig[net] = sig
                return True
            return False
        if d[0] == "bel" or depth > 4:
            return False
        _, t, o = d
        if (t, o) in self.sel:
            return False
        m = win.muxes[(t, o)]
        for k in sorted(range(m.fan_in), key=lambda k: (((t, o), k) not in self.prefer, (k - rot) % m.fan_in)):
            s = m.inputs[k]
            if s.kind == "bel_output":
                continue
            if s.kind == "const":
                if sig == ("0" if s.port.startswith("GND") else "1"):
                    self.sel[(t, o)] = k
                    self.sig[net] = sig
                    return True
                continue
            self.sel[(t, o)] = k
            if self.drive(self.ff.canon(t, s.net), sig, rot, depth + 1):
                self.sig[net] = sig
                return True
            del self.sel[(t, o)]
        return False

    def pin(self, t, o: str, code: int, sig: str, rot: int = 0) -> bool:
        """Mux (t, o) on input `code`, that input carrying `sig`."""
        m = self.win.muxes[(t, o)]
        net = self.ff.canon(t, m.net)
        s = m.inputs[code]
        ok = False
        if (t, o) in self.sel or net in self.sig:
            ok = False
        elif s.kind == "const":
            ok = sig == ("0" if s.port.startswith("GND") else "1")
        elif s.kind != "bel_output":
            self.sel[(t, o)] = code
            ok = self.drive(self.ff.canon(t, s.net), sig, rot)
            if not ok:
                del self.sel[(t, o)]
        if ok:
            self.sel[(t, o)] = code
            self.sig[net] = sig
        else:
            self.fail.append((t, o, code, sig))
        return ok

    def observe(self, net: str, rot: int = 0, maxd: int = 3) -> bool:
        """Make model net `net` visible at a window output (shortest chain of free muxes)."""
        win = self.win

        def go(n: str, d: int) -> bool:
            if win.observable(n):
                return True
            for a in win.fwd.get(n, ()):
                if go(a, d):
                    return True
            if d == 0:
                return False
            rd = win.readers_m.get(n, [])
            for j in range(len(rd)):
                (t, o), k = rd[(j + rot) % len(rd)]
                on = self.ff.canon(t, win.muxes[(t, o)].net)
                if (t, o) in self.sel:
                    if self.sel[(t, o)] == k and go(on, d - 1):
                        return True
                    continue
                self.sel[(t, o)] = k
                self.sig[on] = self.sig.get(n, "obs")
                if go(on, d - 1):
                    return True
                del self.sel[(t, o)]
                del self.sig[on]
            return False
        self.sig.setdefault(net, "obs:" + net)
        for d in range(0, maxd + 1):
            if go(net, d):
                return True
        self.fail.append(("observe", net))
        return False

    def visible(self, net: str, depth: int = 0) -> bool:
        """Model net `net` reaches a window output through the muxes as selected."""
        win = self.win
        if win.observable(net):
            return True
        if depth > 6:
            return False
        if any(self.visible(a, depth + 1) for a in win.fwd.get(net, ())):
            return True
        return any(self.sel.get(i) == k and self.visible(self.ff.canon(i[0], win.muxes[i].net), depth + 1)
                   for i, k in win.readers_m.get(net, ()))

    def cover(self, need: set, rng: random.Random) -> None:
        """Free muxes take codes from `need` ((tile, mux), code) where the mux output can be
        made visible; call before fill."""
        items = sorted(need)
        rng.shuffle(items)
        for i, k in items:
            if i in self.sel:
                continue
            net = self.ff.canon(i[0], self.win.muxes[i].net)
            self.sel[i] = k
            if self.visible(net):
                continue
            nf = len(self.fail)
            had = net in self.sig
            if not self.observe(net, rot=rng.randrange(64)):
                del self.fail[nf:]
                del self.sel[i]
                if not had:
                    self.sig.pop(net, None)

    def covered(self) -> set:
        """((tile, mux), code) selected and visible at a window output, or carrying a harness
        signal into a BEL pin."""
        out = set()
        for i, k in self.sel.items():
            net = self.ff.canon(i[0], self.win.muxes[i].net)
            if not self.sig.get(net, "obs").startswith("obs") or self.visible(net):
                out.add((i, k))
        return out

    def fill(self, rng: random.Random) -> None:
        for (t, o), m in sorted(self.win.muxes.items()):
            if (t, o) not in self.sel:
                self.sel[(t, o)] = rng.randrange(m.fan_in)

    def sels(self, t) -> dict:
        return {o: k for (tt, o), k in self.sel.items() if tt == t}

    def signals(self) -> dict[str, list[int]]:
        """signal -> flat bits of the border inputs that carry it."""
        out = defaultdict(list)
        for net, s in self.insig.items():
            out[s].append(self.win.border[net])
        return out
