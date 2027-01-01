#!/usr/bin/env python3
"""Fabric model: nets, ops and evaluation of a set of tile configs (base of FullFabric).

Nets: "<tile>/<tile net>"; a tile input is the net of the output that drives it. The
switch matrix, LUTs (XOR, combinational unless given), MUX8LUT and pass-throughs of every
tile as in the tile model; the fabric model is their composition, evaluated bit-parallel
over the input vectors (ops / run), graded per mux code (grade) and, with the flops and
memories as three-valued state, clocked (seq_expected, stim_clocked). The fabric itself
(tiles, wiring, border, stimulus layout) comes from the subclass (fullfabric.FullFabric,
generic.GenericFabric).
"""
from __future__ import annotations


import numpy as np

from fabtest.model import sm_configs as sc  # noqa: E402

M = sc.MUXES


def _mbit_idx(k: int) -> list[int]:
    """The MULADD inputs (A0..A7, B0..B7, C0..C19) that Q bit k depends on: the low bits of a
    product and of a sum only depend on the low bits of the operands (sign extension: A7 and
    B7 are in from k = 7 on). The gates have the same cones (checked on the demo netlist)."""
    m = min(k, 7) + 1
    return list(range(m)) + list(range(8, 8 + m)) + list(range(16, 17 + k))


MBIT = [_mbit_idx(k) for k in range(20)]


def _deps(op: str, a) -> list[str]:
    if op in ("b", "n", "r"):   # r: W_IO A_Q / B_Q, the pad of the edge before (its only input)
        return [a]
    if op in ("c", "q", "Q"):   # Q: BRAM read data, state (the read address is registered)
        return []
    if op == "F":   # RegFile read: combinational in the read address only (D: through the clock)
        return list(a[0][1:])
    if op in ("l", "M"):
        return list(a[0])
    if op == "Mb":   # the MULADD bit by bit ("__mbit", route --opt dsppass=2)
        return [a[0][j] for j in MBIT[a[1]]]
    return list(a)


def pin_dirs(arr, sels: dict) -> dict | None:
    """(I/O tile, pad letter) -> "o" (the pad drives the pin once the reset pad falls) or "i" (an
    input), from the "__pin" markers of a config that tests through shared pins (route --opt
    pindir); None in any other config."""
    d = {(t, p): m[k] for t in getattr(arr, "io_tiles", ()) if (m := sels.get(t, {}).get("__pin"))
         for k, p in enumerate(arr.pads(t))}
    return d or None


def observed(arr, sels: dict) -> list[str]:
    """The nets a config is read at: every border output; with "__pin" markers the pins of the
    pads that drive."""
    d = pin_dirs(arr, sels)
    return arr.border_out if d is None else [arr.canon(t, f"{p}_O") for (t, p), v in d.items() if v == "o"]


def grade_ops(arr, sels: dict) -> tuple[list, list[str]]:
    """(ops, observed nets) of the router's grade. In a "__pin" config the pin of a driving pad is a
    net of its own, "<net>|pin", and what the fabric reads from that pad is the tester's value: the
    grade has every LUT combinational, so a memory pin on such a pad would close a loop through the
    memory that the registered fabric does not have."""
    ops, d = arr.ops(sels), pin_dirs(arr, sels)
    if d is None:
        return ops, arr.border_out
    outs = set(observed(arr, sels))
    first = [(n, "b", a[1]) for n, _op, a in ops if n in outs]
    return first + [(f"{n}|pin", op, a) if n in outs else (n, op, a) for n, op, a in ops], \
        [f"{n}|pin" for n in observed(arr, sels)]


def _muladd_bit(get, a, width: int) -> int:
    """Op Mb: Q bit k of a MULADD at config 0 from the inputs it depends on (the others 0,
    which cannot change bit k); get(net) -> bit vector."""
    key, k = a
    vals = [0] * len(key)
    for j in MBIT[k]:
        vals[j] = get(key[j])
    return _muladd(vals, width)[k]


def _muladd_bit3(v: dict, a) -> tuple[int, int]:
    """Op Mb, dual rail: X when an input bit k depends on is X."""
    iv = [v[a[0][j]] for j in MBIT[a[1]]]
    if any(h and l for h, l in iv):
        return (1, 1)
    q = _muladd_bit(lambda p: v[p][0], a, 1)
    return (q, 1 - q)


def _lut_bits(tt: int, ins: list[int], full: int) -> int:
    """Two-valued LUT on bit vectors: OR over the table's 1 entries of the matching minterm."""
    r = 0
    for e in range(1 << len(ins)):
        if (tt >> e) & 1:
            m = full
            for j, x in enumerate(ins):
                m &= x if (e >> j) & 1 else ~x & full
            r |= m
    return r


def _muladd(vals: list[int], width: int) -> list[int]:
    """MULADD at config 0 (DSP_bot BEL: no registers, unsigned): Q = A * B + C mod 2^20.
    vals: bit vectors (width lanes) of A0..A7, B0..B7, C0..C19 -> Q0..Q19."""
    import numpy as np
    nby = (width + 7) // 8

    def bits(x: int):
        return np.unpackbits(np.frombuffer(x.to_bytes(nby, "little"), np.uint8), bitorder="little")[:width]
    b = [bits(x).astype(np.int64) for x in vals]
    A = sum(b[i] << i for i in range(8))
    B = sum(b[8 + i] << i for i in range(8))
    C = sum(b[16 + i] << i for i in range(20))
    Q = (A * B + C) & ((1 << 20) - 1)
    return [int.from_bytes(np.packbits(((Q >> k) & 1).astype(np.uint8), bitorder="little").tobytes(), "little")
            for k in range(20)]


class Array:


    def forbidden_src(self, t, o: str, k: int) -> bool:
        """Code k of mux o of tile t selects a source with an unknown value (never selected):
        the W_IO registered pad inputs; in the full fabric also the BEL outputs of the
        unmodelled tile types and every net they reach through fixed wiring."""
        s = self.MT(t)[o].inputs[k]
        if s.kind == "const":
            return False
        tainted = getattr(self, "tainted_wq" if getattr(self, "wq", False) else "tainted", None)
        if tainted is not None and self.canon(t, s.net) in tainted:
            return True
        if self.generic(t) is not None:
            return s.kind == "bel_output" and s.net not in self.bel_ops(t)
        io = self.io_tile(t)
        return io is not None and not getattr(self, "wq", False) and s.net in io.Q_SOURCES


    def io_tile(self, t):
        """The model of an I/O tile (wio_model.IoTile), None for any other tile."""
        return None


    def real(self, t) -> list[str]:
        return [o for o, m in self.MT(t).items() if m.model != "direct"]


    def net(self, t, n: str) -> str:
        return f"{self.tn(t)}/{n}"


    def canon(self, t, n: str) -> str:
        """Array net of tile net n: a driven tile input is the neighbour's output."""
        key = (t, n)
        r = self._cmemo.get(key)
        if r is None:
            r = self._cmemo[key] = self._canon(t, n)
        return r


    # ------------------------------------------------------------ model

    def ops(self, sels: dict, luts: dict | None = None) -> list[tuple[str, str, object]]:
        """(net, op, args) of the whole array, topologically sorted.
        sels: tile -> mux selects; luts: tile -> LUT -> (truth table, I0 from
        Ci, FF, reset value), default XOR, I0 = I[0], combinational. ops: b copy,
        c const, x XOR-4 LUT, l LUT (args: index nets I0mux..I3, table), q
        registered LUT output (the flop), m carry majority, s MUX8LUT 2:1."""
        raw = {"GND": ("c", 0), "XU": ("c", 0)} if self.fabric else {}
        for t in self.tiles:
            sel = sels[t]
            cn = lambda n, t=t: self.canon(t, n)  # noqa: E731
            mop = self._mop
            for o, m in self.MT(t).items():
                k = sel.get(o, 0) if m.model != "direct" else 0
                op = mop.get((t, o, k))
                if op is None:
                    s = m.inputs[k]
                    op = mop[(t, o, k)] = (cn(m.net), ("c", 0 if s.port.startswith("GND") else self.FULL)
                                          if s.kind == "const" else ("b", cn(s.net)))
                raw[op[0]] = op[1]
            gt = self.generic(t)
            if gt is not None:   # other tile types: pass-throughs; BEL outputs never selected
                for o, i in gt.passes.items():
                    raw[cn(o)] = ("b", cn(i))
                bel = self.bel_ops(t)
                mb = sel.get("__mbit")   # route --opt dsppass=2: the MULADD bit by bit (op Mb)
                for n in gt.bel_out:
                    op = bel.get(n, ("c", 0))
                    raw.setdefault(cn(n), ("Mb", op[1]) if mb and op[0] == "M" else op)
                continue
            io = self.io_tile(t)
            if io is not None:   # its BELs (model/wio_model.py)
                wq = sel.get("__wq") or getattr(self, "wq", False)
                pin = sel.get("__pin")
                for k, p in enumerate(io.pads):
                    raw[cn(f"{p}_O")] = ("b", cn(f"{p}_O_top"))
                    if pin and pin[k] == "o":   # route --opt pindir: the shared pin, the pad's own
                        # output unless T releases it (T = 1: the tester's value)
                        raw[cn(f"{p}_O")] = ("s", [cn(f"{p}_I"), cn(f"{p}_O_top"), cn(f"{p}_T")])
                    # A_Q / B_Q: the pad of the edge before (op r) in a config marked "__wq"
                    # (route --opt wioreg), else unknown and never selected (X until clocked)
                    raw[cn(f"{p}_Q")] = ("r", cn(f"{p}_O" if pin else f"{p}_O_top")) if wq else ("c", 0)
                    raw[cn(f"{p}_I_top")] = ("b", cn(f"{p}_I"))
                    raw[cn(f"{p}_T_top")] = ("n", cn(f"{p}_T"))
                cb = sel.get("__cbits", 0)
                for k, n in enumerate(io.CBITS):
                    raw[cn(n)] = ("c", self.FULL if (cb >> k) & 1 else 0)
                continue
            st = self._static.get(t)
            if st is None:
                st = {}
                for o, i in sc.PASS.items():
                    st[cn(o)] = ("b", cn(i))
                for x in sc.LUTS:
                    st[cn(f"L{x}_O")] = ("x", [cn(f"L{x}_I{j}") for j in range(4)])
                    st[cn(f"L{x}_Co")] = ("m", [cn(p) for p in sc.lut_deps(x)[f"L{x}_Co"]])
                for out, ins in sc.mux8_deps(0, 0).items():
                    st[cn(out)] = ("s", [cn(p) for p in ins])
                self._static[t] = st
            raw.update(st)
            m8 = sel.get("__m8", 0)   # MUX8LUT mode c0 + 2 c1 (route --opt m8): its own muxes
            if m8:
                for out, ins in sc.mux8_deps(m8 & 1, m8 >> 1).items():
                    raw[cn(out)] = ("s", [cn(p) for p in ins])
            for x, val in sel.get("__lut", {}).items():   # constant / fixed-table LUTs (RegFile, BRAM)
                if isinstance(val, dict) and val.get("ff"):   # a registered helper (--opt brtog): 0 in the
                    raw[cn(f"L{x}_O")] = ("c", 0)             # two-valued model, the flop with luts (below)
                elif isinstance(val, dict):
                    raw[cn(f"L{x}_O")] = ("l", ([cn(f"L{x}_I{j}") for j in range(4)], val["tt"]))
                else:
                    raw[cn(f"L{x}_O")] = ("c", self.FULL if val else 0)
            for x in sel.get("__ci", ()):   # carry mode (fabtest pack): I0 of the LUT from Ci
                if x not in sel.get("__lut", {}):
                    raw[cn(f"L{x}_O")] = ("x", [cn(f"L{x}_Ci")] + [cn(f"L{x}_I{j}") for j in (1, 2, 3)])
            for x in sc.LUTS:
                lc = (luts or {}).get(t, {}).get(x)
                if lc is None or not isinstance(sel.get("__lut", {}).get(x, {}), dict):   # a constant stays one
                    continue
                elif lc[2]:
                    raw[cn(f"L{x}_O")] = ("q", None)
                else:
                    idx = [cn(f"L{x}_Ci") if lc[1] else cn(f"L{x}_I0")] + [cn(f"L{x}_I{j}") for j in (1, 2, 3)]
                    raw[cn(f"L{x}_O")] = ("l", (idx, lc[0]))
        for n in getattr(self, "rings", ()):   # undriven wire rings: no value (tainted, never read)
            if n in raw:
                raw[n] = ("c", 0)
        deps = {n: _deps(op, a) for n, (op, a) in raw.items()}
        order, state = [], {}
        for n0 in sorted(raw):
            if n0 in state:
                continue
            stack = [(n0, iter(deps[n0]))]
            state[n0] = 1
            while stack:
                n, it = stack[-1]
                for p in it:
                    if p in raw and p not in state:
                        state[p] = 1
                        stack.append((p, iter(deps[p])))
                        break
                else:
                    stack.pop()
                    state[n] = 2
                    order.append(n)
        return [(n, *raw[n]) for n in order]

    def deps(self, sels: dict, luts: dict | None = None) -> dict[str, list[str]]:
        return {n: _deps(op, a) for n, op, a in self.ops(sels, luts)}

    def cycles(self, sels: dict, luts: dict | None = None) -> list[set[str]]:
        """Combinational loops (luts: LUT configs, e.g. I0 from Ci adds Ci -> O)."""
        from fabtest.sim.graph import tarjan
        d = self.deps(sels, luts)
        comps = tarjan(sorted(d), lambda n: [p for p in d.get(n, ()) if p in d])
        return [set(c) for c in comps if len(c) > 1 or c[0] in d.get(c[0], ())]

    def run(self, ops, forced: str | None = None, fval: int = 0) -> dict[str, int]:
        v = dict(self.invec)
        if forced is not None:
            v[forced] = fval
        F = self.FULL
        mc: dict = {}
        for n, op, a in ops:
            if n == forced:
                continue
            if op == "b" or op == "r":   # r: two-valued model, the pad itself (one edge later)
                v[n] = v[a]
            elif op == "M":
                key = tuple(a[0])
                if key not in mc:
                    mc[key] = _muladd([v[p] for p in key], self.NS)
                v[n] = mc[key][a[1]]
            elif op == "Mb":
                v[n] = _muladd_bit(v.__getitem__, a, self.NS)
            elif op == "F":   # RegFile read (two-valued model: the written data, D, if already known)
                v[n] = v.get(a[0][0], 0)
            elif op == "l":
                v[n] = _lut_bits(a[1], [v[q] for q in a[0]], F)
            elif op == "Q":   # BRAM read (two-valued model: the write data, if already known)
                v[n] = v.get(a[0][0], 0)
            elif op == "c":
                v[n] = a
            elif op == "n":
                v[n] = ~v[a] & F
            elif op == "x":
                v[n] = v[a[0]] ^ v[a[1]] ^ v[a[2]] ^ v[a[3]]
            elif op == "m":
                x, y, z = v[a[0]], v[a[1]], v[a[2]]
                v[n] = (x & y) | (x & z) | (y & z)
            elif op == "s":
                x, y, s = v[a[0]], v[a[1]], v[a[2]]
                v[n] = (s & y) | (~s & F & x)
            else:   # REVIEW M4: never evaluated as a mux
                raise ValueError(f"fabric model: op {op!r} of {n} unknown")
        return v

    def break_loops(self, sels: dict, max_moves: int = 2000, luts: dict | None = None,
                    pinned: set = frozenset()) -> list:
        """Move one switch-matrix mux per array-level loop to its next input
        (smallest fan-in first, as sm_configs.break_loops) until none is left.
        pinned: (tile, mux) never moved (routes a config depends on, e.g. constants)."""
        from fabtest.sim.graph import loop_graph
        log, moves = [], {}
        # the dependency graph of every net, built once; a move changes one mux output's
        # dependency (the same graph cycles() rebuilds, and the same first loop)
        d = {n: _deps(op, a) for n, op, a in self.ops(sels, luts)}
        names = sorted(d)
        idx = {n: j for j, n in enumerate(names)}
        lg = loop_graph([[idx[p] for p in d[n] if p in idx] for n in names])
        # The muxes a move can take, with their input net indices (None, here -1: a constant or a
        # net outside the graph, never in a loop). LoopGraph.next_move runs the loop search and
        # picks the movable mux of the smallest rank in the first loop (rank: the order of the min
        # over (fan-in, tile name, mux name), so the same mux as the min over the loop's tuples).
        # FABTEST_LOOP_CHECK=1 also takes that min here, per move, and stops if the two differ.
        import os
        check = os.environ.get("FABTEST_LOOP_CHECK") == "1"
        rank = self._mux_rank()
        by_net: dict = {}   # check only: mux output net index -> [(fan_in, tile name, mux, tile, index, inputs)]
        info, node_l, fan_l, rank_l, sel_l, src_l, off_l = [], [], [], [], [], [], [0]
        for t in self.tiles:
            tn = self.tn(t)
            st = sels[t]
            for o in self.real(t):
                if (t, o) in pinned:
                    continue
                m = self.MT(t)[o]
                j = idx.get(self.canon(t, m.net))
                if j is not None:
                    src = [None if s.kind == "const" else idx.get(self.canon(t, s.net)) for s in m.inputs]
                    info.append((t, o, j))
                    node_l.append(j)
                    fan_l.append(m.fan_in)
                    rank_l.append(rank[(t, o)])
                    sel_l.append(st.get(o, -1))
                    src_l.extend(-1 if x is None else x for x in src)
                    off_l.append(len(src_l))
                    if check:
                        by_net.setdefault(j, []).append((m.fan_in, tn, o, t, j, src))
        lg.set_muxes(node_l, fan_l, rank_l, off_l, src_l, sel_l, [0] * len(info))
        for _ in range(max_moves):
            mid, ncomp = lg.next_move()
            if not ncomp:
                return log
            if check:
                comp = set(lg.first_cycle())
                cand = [(fan, tn, o, t, j) for jj in comp for fan, tn, o, t, j, src in by_net.get(jj, ())
                        if src[sels[t][o]] in comp and moves.get((t, o), 0) < fan - 1]
                want = min(cand)[2:] if cand else None   # (mux, tile, index)
                got = (info[mid][1], info[mid][0], info[mid][2]) if mid >= 0 else None
                if want != got or len(comp) != ncomp:
                    raise SystemExit(f"break_loops: LoopGraph.next_move gives {got} ({ncomp} nets), "
                                     f"the min over the loop gives {want} ({len(comp)} nets)")
            if mid < 0:
                raise SystemExit(f"array loop {sorted(names[j] for j in lg.first_cycle())[:6]} has no movable mux")
            t, o, j = info[mid]
            old = sels[t][o]
            m = self.MT(t)[o]
            fan = m.fan_in
            k = (old + 1) % fan
            while self.forbidden_src(t, o, k) and k != old:   # never move onto an unknown source
                k = (k + 1) % fan
                moves[(t, o)] = moves.get((t, o), 0) + 1
            sels[t][o] = k
            moves[(t, o)] = moves.get((t, o), 0) + 1
            lg.set_mux(mid, k, moves[(t, o)])
            s = m.inputs[k]
            src = None if s.kind == "const" else idx.get(self.canon(t, s.net))
            lg.set_succ(j, [] if src is None else [src])
            log.append((self.tn(t), o, old, sels[t][o], ncomp))
        raise SystemExit("array loop breaking did not converge")

    def _mux_rank(self) -> dict:
        """(tile, mux) -> position in the order of (fan-in, tile name, mux name), over every real
        mux of the array; (tile name, mux name) is unique, so the order is total. Built once."""
        r = self.__dict__.get("_bl_rank")
        if r is None:
            keys = sorted((self.MT(t)[o].fan_in, self.tn(t), o, t) for t in self.tiles for o in self.real(t))
            r = self._bl_rank = {(k[3], k[2]): i for i, k in enumerate(keys)}
        return r

    # ------------------------------------------------------------ stimulus


# ---------------------------------------------------------------- grading


def work_items_m(m, k: int) -> set:
    """Model-level items of code k of a mux (LUT4AB, W_IO or any tile type): the stuck-at
    and select faults that selecting k and observing the output would show."""
    def cv(s):
        return 0 if s.port.startswith("GND") else 1
    s = m.inputs[k]
    items = set()
    if s.kind != "const" or cv(s) == 0:
        items.add("t0")
    if s.kind != "const" or cv(s) == 1:
        items.add("t1")
    for i in range(len(m.sel)):
        k2 = k ^ (1 << i)
        if k2 >= m.fan_in:
            continue
        s2 = m.inputs[k2]
        if s.kind == "const" and s2.kind == "const" and cv(s) == cv(s2):
            continue
        items.add(i)
    return items


GRADE_CHUNK = 1500   # muxes per pass: the lane vectors are (chunk + 1) x samples bits wide

_CHUNK_JOB = None   # (function, arguments) for the forked chunk workers


def _chunk_one(chunk):
    fn, args = _CHUNK_JOB
    return fn(*args[:2], chunk, *args[2:])


def chunk_map(fn, arr, sels, chunks: list, *rest) -> list:
    """[fn(arr, sels, chunk, *rest) for chunk in chunks], in order. FABTEST_GRADE_JOBS=N (> 1):
    the chunks in N forked workers (main process only: a pool worker cannot start one)."""
    global _CHUNK_JOB
    import multiprocessing as mp
    import os
    jobs = int(os.environ.get("FABTEST_GRADE_JOBS", "1") or 1)
    if jobs <= 1 or len(chunks) <= 1 or mp.parent_process() is not None:
        return [fn(arr, sels, c, *rest) for c in chunks]
    _CHUNK_JOB = (fn, (arr, sels, *rest))
    try:
        with mp.get_context("fork").Pool(min(jobs, len(chunks))) as pool:
            return pool.map(_chunk_one, chunks)
    finally:
        _CHUNK_JOB = None


def grade(arr: Array, sels: dict, only: list | None = None) -> dict:
    """grade_chunk over chunks of at most GRADE_CHUNK muxes (memory)."""
    ops, _outs = grade_ops(arr, sels)
    vals = {n for n, _, _ in ops}
    muxes = [(t, o) for t in arr.tiles for o, m in arr.MT(t).items() if arr.canon(t, m.net) in vals] \
        if only is None else only
    shown = {}
    chunks = [muxes[c0:c0 + GRADE_CHUNK] for c0 in range(0, len(muxes), GRADE_CHUNK)]
    for part in chunk_map(grade_chunk, arr, sels, chunks, ops):
        shown.update(part)
    return shown


def grade_chunk(arr: Array, sels: dict, only: list, ops=None) -> dict:
    """(tile, mux, code) -> items shown, exact at model level, for every mux
    (or the (tile, mux) pairs in `only`) in one pass: lane block 0 is the
    fault-free array, block i + 1 flips the output net of mux i at every
    sample (Python ints as wide bit vectors: samples x blocks)."""
    gops, outs = grade_ops(arr, sels)
    ops = ops or gops
    muxes = only
    NS, FULL = arr.NS, arr.FULL
    nb = len(muxes) + 1
    REP = sum(1 << (b * NS) for b in range(nb))
    ALL = FULL * REP
    flip = {}
    for i, (t, o) in enumerate(muxes):
        n = arr.canon(t, arr.MT(t)[o].net)
        flip[n] = flip.get(n, 0) | (FULL << ((i + 1) * NS))
    v = {n: val * REP for n, val in arr.invec.items()}
    mc: dict = {}
    for n, op, a in ops:
        if op == "b" or op == "r":
            r = v[a]
        elif op == "M":
            key = tuple(a[0])
            if key not in mc:
                mc[key] = _muladd([v[p] for p in key], NS * nb)
            r = mc[key][a[1]]
        elif op == "Mb":
            r = _muladd_bit(v.__getitem__, a, NS * nb)
        elif op in ("F", "Q"):
            r = v.get(a[0][0], 0)
        elif op == "l":
            r = _lut_bits(a[1], [v[q] for q in a[0]], ALL)
        elif op == "c":
            r = ALL if a else 0
        elif op == "n":
            r = ~v[a] & ALL
        elif op == "x":
            r = v[a[0]] ^ v[a[1]] ^ v[a[2]] ^ v[a[3]]
        elif op == "m":
            x, y, z = v[a[0]], v[a[1]], v[a[2]]
            r = (x & y) | (x & z) | (y & z)
        elif op == "s":
            x, y, s = v[a[0]], v[a[1]], v[a[2]]
            r = (s & y) | (~s & ALL & x)
        else:   # REVIEW M4: never evaluated as a mux
            raise ValueError(f"fabric model: op {op!r} of {n} unknown")
        if n in flip:
            r ^= flip[n]
        v[n] = r
    diff = 0
    for n in outs:
        w = v[n]
        diff |= w ^ ((w & FULL) * REP)
    base = {n: w & FULL for n, w in v.items()}
    shown = {}
    for i, (t, o) in enumerate(muxes):
        ob = (diff >> ((i + 1) * NS)) & FULL
        if not ob:
            continue
        m = arr.MT(t)[o]
        k = sels[t].get(o, 0) if m.model != "direct" else 0
        s = m.inputs[k]

        def val(src):
            return (0 if src.port.startswith("GND") else FULL) if src.kind == "const" else base[arr.canon(t, src.net)]
        a = val(s)
        items = set()
        if ob & ~a & FULL:
            items.add("t0")
        if ob & a:
            items.add("t1")
        for b in range(len(m.sel)):
            k2 = k ^ (1 << b)
            if k2 < m.fan_in and ob & (a ^ val(m.inputs[k2])):
                items.add(b)
        shown[(t, o, k)] = items
    return shown


# ---------------------------------------------------------------- clocked (registered LUTs)

def lut_index_nets(arr: Array, t, x: str, i0ci: int) -> list[str]:
    return [arr.canon(t, f"L{x}_Ci") if i0ci else arr.canon(t, f"L{x}_I0")] + \
        [arr.canon(t, f"L{x}_I{j}") for j in (1, 2, 3)]


def _lut3(tt: int, ins: list[tuple[int, int]]) -> tuple[int, int]:
    """Dual-rail LUT: any X input -> X (as pessimistic as the gate-level mux tree)."""
    if any(h and l for h, l in ins):
        return (1, 1)
    b = (tt >> sum(h << j for j, (h, _l) in enumerate(ins))) & 1
    return (b, 1 - b)


_SEQ_GEN: dict = {}


def _drop_copies(ops: list, need: set, preset: set) -> list:
    """ops without the wire copies ("b") nobody reads outside the step: the ops that read such a
    copy read its source instead. A copy stays when its net is in need or is read by a callback
    (F, M), when it overwrites a preset net, or when its source is not set yet."""
    called = {p for _n, op, a in ops if op in ("F", "M", "Mb") for p in a[0]}
    pos = {n: i for i, (n, _, _) in enumerate(ops)}
    root: dict = {}

    def r(p):
        return root.get(p, p)
    out = []
    for i, (n, op, a) in enumerate(ops):
        if op == "b" and n not in preset and (pos[a] < i if a in pos else a in preset):
            root[n] = r(a)
            if n in need or n in called:
                out.append((n, op, root[n]))
            continue
        if op in ("b", "n", "r"):
            a = r(a)
        elif op in ("x", "m", "s"):
            a = [r(p) for p in a]
        elif op == "l":
            a = ([r(p) for p in a[0]], a[1])
        out.append((n, op, a))
    return out


def _seq_gen(ops: list, unknown: set, flop_of: dict, need: set | None = None, preset: set = frozenset()):
    """seq_expected's combinational step as one generated function (the same operations in the
    same order as the interpreted loop, without its per-op dispatch); cached by the ops.
    need: the nets read outside the step; the wire copies of other nets are left out
    (_drop_copies; preset: the nets set before the step). None: every net.
    Returns (function, constants) or None for an op it does not know."""
    import hashlib
    import pickle
    part = None if need is None else (sorted(need), sorted(preset))
    key = hashlib.sha1(pickle.dumps((ops, sorted(unknown), part), protocol=4)).hexdigest()
    hit = _SEQ_GEN.get(key)
    if hit is not None:
        return hit
    if need is not None:
        ops = _drop_copies(ops, need, preset)
    K: list = []

    def k(x):
        K.append(x)
        return f"K[{len(K) - 1}]"
    lines = ["def _step(v, K, mc, q, F, M, Q, L3):"]
    for n, op, a in ops:
        N = repr(n)
        if op == "n":
            lines.append(f" v[{N}] = v[{a!r}][::-1]")
        elif op == "Q":
            lines.append(f" v[{N}] = Q({k(a)})")
        elif op == "r":   # W_IO register (comb_Q)
            lines.append(f" v[{N}] = Q({k(('w', n))})")
        elif op == "F":
            lines.append(f" v[{N}] = F(v, {k(a)})")
        elif op == "M":
            lines.append(f" v[{N}] = M(v, mc, {k(a)})")
        elif op == "Mb":   # M with mc None: the bit alone (comb_M)
            lines.append(f" v[{N}] = M(v, None, {k(a)})")
        elif op == "q":
            lines.append(f" v[{N}] = q[{k(flop_of[n])}]")
        elif op == "b":
            lines.append(f" v[{N}] = v[{a!r}]")
        elif op == "c":
            val = (1, 1) if n in unknown else (1, 0) if a else (0, 1)
            lines.append(f" v[{N}] = {val!r}")
        elif op == "l":
            lines.append(f" v[{N}] = L3({a[1]!r}, [{', '.join(f'v[{p!r}]' for p in a[0])}])")
        elif op == "x":
            lines.append(f" h, l = v[{a[0]!r}]")
            for p in a[1:]:
                lines.append(f" h2, l2 = v[{p!r}]")
                lines.append(" h, l = (h & l2) | (l & h2), (h & h2) | (l & l2)")
            lines.append(f" v[{N}] = (h, l)")
        elif op == "m":
            lines.append(f" (h1, l1), (h2, l2), (h3, l3) = v[{a[0]!r}], v[{a[1]!r}], v[{a[2]!r}]")
            lines.append(f" v[{N}] = ((h1 & h2) | (h1 & h3) | (h2 & h3), (l1 & l2) | (l1 & l3) | (l2 & l3))")
        elif op == "s":
            lines.append(f" (ha, la), (hb, lb), (hs, ls) = v[{a[0]!r}], v[{a[1]!r}], v[{a[2]!r}]")
            lines.append(f" v[{N}] = (1, 1) if hs and ls else ((hs & hb) | (ls & ha), (hs & lb) | (ls & la))")
        else:
            return None
    if len(lines) == 1:
        lines.append(" pass")
    ns: dict = {}
    exec(compile("\n".join(lines), "<seq_expected step>", "exec"), ns)
    if len(_SEQ_GEN) >= 8:
        _SEQ_GEN.pop(next(iter(_SEQ_GEN)))
    hit = _SEQ_GEN[key] = (ns["_step"], K)
    return hit


def seq_expected(arr: Array, sels: dict, plan: dict, vecs: list[int],
                 luts: dict | None = None, partial: bool = False, trace=None,
                 reads=None) -> tuple[list[int], list[str]]:
    """Clocked array: per vector inputs, UserCLK rising edge, sample.
    luts: tile -> LUT -> (truth table, I0 from Ci, FF, reset value); default
    (from plan, the clocked SR / EN configs): XOR, I0 = I[0], registered,
    reset value plan[t][x][2]. Flop: EN ? (SR ? reset value : LUT out) : hold.
    Dual-rail 3-valued (h, l), at least as pessimistic as the gates (an X
    select, EN, SR or LUT input gives X). Returns (sample flag per vector,
    expected strings): a vector is sampled once every flop of a registered
    LUT is defined. partial: every vector with a defined border output is
    sampled, X outputs as "x" (not compared). trace (partial only, diagnostics: sim/xdiag.py):
    called per vector k as trace(k, values before the edge, values sampled after it). reads:
    the nets trace reads; with it (or without trace) the values hold only the nets read, the
    other wire copies are not made. FABTEST_SEQ_GEN: "full" makes every copy, "0" interprets,
    "check" compares each step with the interpreted one."""
    if luts is None:
        luts = {t: {x: (sc.cell.XOR_TT, 0, 1, plan[t][x][2]) for x in sc.LUTS} for t in arr.lut_tiles}
    ops = arr.ops(sels, luts)
    outs = observed(arr, sels)
    q = {(t, x): (1, 1) for t in arr.lut_tiles for x in sc.LUTS}
    flop_of = {arr.canon(t, f"L{x}_O"): (t, x) for t in arr.lut_tiles for x in sc.LUTS}
    regs = [(t, x) for t in arr.lut_tiles for x in sc.LUTS if luts[t][x][2]]

    # undriven nets (X in the gates) and the unknown seeds ops() writes as ("c", 0): unmodelled
    # BEL outputs, the W_IO registered pad inputs (fullfabric._taint)
    unknown = set(getattr(arr, "rings", ())) | {"XU"} | set(getattr(arr, "x_seeds", ()))

    # RAM_IO pass registers ("__bel" markers, route --opt passreg): a registered InPass bit reads
    # the BlockRAM read data of the edge before (ireg), a registered OutPass bit gives the
    # BlockRAM the fabric value of the edge before (oreg); both flops X at power-up
    if hasattr(arr, "pass_regs"):
        p_in, p_out = arr.pass_regs(sels)
    elif any("__bel" in s for s in sels.values()):
        raise SystemExit("fabtest: \"__bel\" markers need the spec model (model/generic.py)")
    else:
        p_in, p_out = (), ()
    ireg = {key: (1, 1) for key in p_in}
    oreg = {n: (1, 1) for n in p_out}

    # W_IO registered pad inputs (op r, "__wq" markers, route --opt wioreg): A_Q / B_Q <= the
    # pad on each edge, X at power-up
    wsrc = {n: a for n, op, a in ops if op == "r"}
    wreg = {n: (1, 1) for n in wsrc}

    # MULADD modes ("__bel" markers on DSP tiles, route --opt dspmode): ConfigBits 0..2 operand
    # registers (A, B, C of the edge before), 3 ACC (sum_in = accumulator), 4 signExtension (std.Muladd.sign_mode),
    # 5 ACCout (Q = accumulator); accumulator <= clr ? 0 : sum (X clr: X); registers X at power-up;
    # any X operand: the whole sum X (at least as pessimistic as the gates)
    dmode = arr.dsp_modes(sels) if hasattr(arr, "dsp_modes") else {}
    XB = (1, 1)
    dst = {key: {"A": [XB] * 8, "B": [XB] * 8, "C": [XB] * 20, "acc": [XB] * 20} for key in dmode}

    def dsp_sum(key, v):
        mode, p = dmode[key]
        st = dst[key]
        opa = st["A"] if mode & 1 else [v[n] for n in p["A"]]
        opb = st["B"] if mode & 2 else [v[n] for n in p["B"]]
        sin = st["acc"] if mode & 8 else st["C"] if mode & 4 else [v[n] for n in p["C"]]
        if any(h and l for h, l in opa + opb + sin):
            return [XB] * 20
        a, b, c = (sum(h << i for i, (h, _) in enumerate(x)) for x in (opa, opb, sin))
        if mode & 16 and p["sign"] == "signed":
            a, b = a - ((a & 128) << 1), b - ((b & 128) << 1)
        m = a * b
        if mode & 16 and p["sign"] == "high":   # bit 15 of the unsigned product repeated
            m -= (m & 0x8000) << 1
        s = (m + c) & 0xFFFFF
        return [((s >> k) & 1, 1 - ((s >> k) & 1)) for k in range(20)]

    def dsp_clock(v):
        new = {}
        for key, (mode, p) in dmode.items():
            s = dsp_sum(key, v)
            ch, cl = v.get(p["clr"], XB)
            acc = [(0, 1)] * 20 if not cl else s if not ch else [XB] * 20   # X clr: X
            new[key] = {"acc": acc, **{x: [v[n] for n in p[x]] for x in "ABC"}}
        for key, st in new.items():
            dst[key].update(st)

    import os as _os
    gen_mode = _os.environ.get("FABTEST_SEQ_GEN", "1")

    def comb_ref(inp: int):
        v = {}
        for j, n in enumerate(arr.border_in):
            b = (inp >> j) & 1
            v[n] = (b, 1 - b)
        v["GND"] = (0, 1)
        v["XU"] = (1, 1)
        mc: dict = {}
        for n, op, a in ops:
            if op == "n":
                v[n] = v[a][::-1]
            elif op == "Q":   # BRAM read data (bram_clock: after each edge)
                k, i = a[1]
                v[n] = ireg[(k, i)] if (k, i) in ireg else bst[k]["q"][i]
            elif op == "F":   # RegFile read: mem[address], X for an X address or entry
                t, port, k = a[1]
                adr = [v[p] for p in a[0][1:]]
                v[n] = (1, 1) if any(h and l for h, l in adr) else \
                    mem[t][sum(h << i for i, (h, _) in enumerate(adr))][k]
            elif op == "M":   # any X input: every output X (at least as pessimistic as the gates)
                key = tuple(a[0])
                if key in dmode and key not in mc:
                    mc[key] = dst[key]["acc"] if dmode[key][0] & 32 else dsp_sum(key, v)
                elif key not in mc:
                    iv = [v[p] for p in key]
                    mc[key] = [(1, 1)] * 20 if any(h and l for h, l in iv) else \
                        [(q, 1 - q) for q in _muladd([h for h, _ in iv], 1)]
                v[n] = mc[key][a[1]]
            elif op == "Mb":   # the bit alone: X when an input it depends on is X
                if tuple(a[0]) in dmode:
                    raise SystemExit('fabtest: "__mbit" on a MULADD with a mode (dspmode config)')
                v[n] = _muladd_bit3(v, a)
            elif op == "q":
                v[n] = q[flop_of[n]]
            elif op == "r":
                v[n] = wreg[n]
            elif op == "b":
                v[n] = v[a]
            elif op == "c":
                v[n] = (1, 1) if n in unknown else (1, 0) if a else (0, 1)
            elif op == "l":
                v[n] = _lut3(a[1], [v[p] for p in a[0]])
            elif op == "x":
                h, l = v[a[0]]
                for p in a[1:]:
                    h2, l2 = v[p]
                    h, l = (h & l2) | (l & h2), (h & h2) | (l & l2)
                v[n] = (h, l)
            elif op == "m":
                (h1, l1), (h2, l2), (h3, l3) = (v[p] for p in a)
                v[n] = ((h1 & h2) | (h1 & h3) | (h2 & h3), (l1 & l2) | (l1 & l3) | (l2 & l3))
            elif op == "s":
                (ha, la), (hb, lb), (hs, ls) = (v[p] for p in a)
                # X select: X (at least as pessimistic as the gates)
                v[n] = (1, 1) if hs and ls else ((hs & hb) | (ls & ha), (hs & lb) | (ls & la))
            else:   # REVIEW M4: never evaluated as a mux
                raise ValueError(f"fabric model: op {op!r} of {n} unknown")
        return v

    def comb_F(v, a):
        t, port, k = a[1]
        adr = [v[p] for p in a[0][1:]]
        return (1, 1) if any(h and l for h, l in adr) else \
            mem[t][sum(h << i for i, (h, _) in enumerate(adr))][k]

    def comb_M(v, mc, a):
        if mc is None:   # op Mb (_seq_gen)
            if tuple(a[0]) in dmode:
                raise SystemExit('fabtest: "__mbit" on a MULADD with a mode (dspmode config)')
            return _muladd_bit3(v, a)
        key = tuple(a[0])
        if key in dmode and key not in mc:
            mc[key] = dst[key]["acc"] if dmode[key][0] & 32 else dsp_sum(key, v)
        elif key not in mc:
            iv = [v[p] for p in key]
            mc[key] = [(1, 1)] * 20 if any(h and l for h, l in iv) else \
                [(q_, 1 - q_) for q_ in _muladd([h for h, _ in iv], 1)]
        return mc[key][a[1]]

    def comb_Q(a):
        if a[0] == "w":   # W_IO A_Q / B_Q (op r)
            return wreg[a[1]]
        k, i = a[1]
        return ireg[(k, i)] if (k, i) in ireg else bst[k]["q"][i]

    def comb_once(inp: int):
        if gen is None:
            return comb_ref(inp)
        v = {}
        for j, n in enumerate(arr.border_in):
            b = (inp >> j) & 1
            v[n] = (b, 1 - b)
        v["GND"] = (0, 1)
        v["XU"] = (1, 1)
        gen[0](v, gen[1], {}, q, comb_F, comb_M, comb_Q, _lut3)
        if gen_mode == "check":
            ref = comb_ref(inp)
            if any(ref.get(n) != val for n, val in v.items()) or any((n in ref) != (n in v) for n in need or ref):
                raise SystemExit("fabtest: generated seq_expected step differs from the interpreted one")
        return v

    rf = getattr(arr, "rf_pins", {})
    mem = {t: [[(1, 1)] * 4 for _ in range(32)] for t in rf}   # RegFile entries, X at power-up

    def rf_write(v):
        """UserCLK edge: mem[W_ADR] <= D when W_en; an X enable or address makes every
        entry it may hit X where the value would change."""
        for t, p in rf.items():
            eh, el = v[p["en"]]
            if not eh:
                continue
            adr = [v[n] for n in p["W"]]
            cand = [a for a in range(32) if all((h if (a >> i) & 1 else l) for i, (h, l) in enumerate(adr))]
            d = [v[n] for n in p["D"]]
            sure = el == 0 and len(cand) == 1
            for a in cand:
                mem[t][a] = list(d) if sure else [old if old == new else (1, 1)
                                                  for old, new in zip(mem[t][a], d)]

    # BRAMs (full fabric with BlockRAMs): 256 x 32, X until written; BlockRAM_1KB as its
    # RTL: C0 C1 write width (32 / 16 / 8 bit, half / byte from wr_data[17:16], 3: no
    # write), C2 C3 read width (half / byte from wr_data[25:24] registered), C4 write every
    # cycle (else write enable wr_data[20]), C5 output register; an X C bit: every read X
    br = getattr(arr, "bram_pins", {})
    XW = [(1, 1)] * 32
    bst = {k: {"mem": {}, "a1": [(1, 1)] * 8, "col": (1, 1), "sel": [(1, 1)] * 2,
               "oreg": list(XW), "q": list(XW), "rc": "x"} for k in br}   # rc: C2 C3 C5 that q was formed with
    for k in br:   # what-if (bels/std.py "bypass"): the SRAM bypassed, read data = last write data
        if br[k].get("bypass"):
            bst[k].update(bypass=1, byp=list(XW))

    def defd(x):
        return not (x[0] and x[1])

    def num(bits):   # dual-rail bits (LSB first) -> int, None if any X
        return None if not all(defd(b) for b in bits) else sum(b[0] << j for j, b in enumerate(bits))

    def merge(a, b):
        return a if a == b else (1, 1)

    def rd_muxed(st, rdc):
        """BlockRAM_1KB rd_dout_muxed from the current state."""
        if st.get("bypass"):
            dout = list(st["byp"])
        elif st["col"] != (0, 1) or not all(defd(b) for b in st["a1"]):
            dout = list(XW)
        else:
            dout = list(st["mem"].get(num(st["a1"]), XW))
        out = list(dout)
        sel = st["sel"]
        if rdc == 1:
            s0 = sel[0]
            for i in range(16):
                lo, hi = dout[i], dout[16 + i]
                out[i] = lo if s0 == (0, 1) else hi if s0 == (1, 0) else merge(lo, hi)
        elif rdc == 2:
            sv = num(sel)
            for i in range(8):
                cands = [dout[8 * b + i] for b in range(4)] if sv is None else [dout[8 * sv + i]]
                r = cands[0]
                for c in cands[1:]:
                    r = merge(r, c)
                out[i] = r
        return out

    def comb(inp: int):
        """The nets for the inputs inp. The read width (C2 C3) and output register (C5) selects of a
        BlockRAM act without a clock: read data formed with other values of them is formed again."""
        v = comb_once(inp)
        for _ in br:
            again = False
            for k, p in br.items():
                st = bst[k]
                c = [oreg.get(p["C"][j], v[p["C"][j]]) for j in (2, 3, 5)]
                now = tuple(x[0] for x in c) if all(defd(x) for x in c) else "x"
                if st["rc"] == now:
                    continue
                q_new = list(XW) if now == "x" else st["oreg"] if now[2] else rd_muxed(st, 2 * now[0] + now[1])
                again |= q_new != st["q"]
                st["q"], st["rc"] = q_new, now
            if not again:
                return v
            v = comb_once(inp)
        return v

    def bram_clock(v):
        for k, p in br.items():
            st = bst[k]
            c = [v[n] for n in p["C"]]
            if not all(defd(x) for x in c):
                st.update(mem={}, a1=[(1, 1)] * 8, col=(1, 1), oreg=list(XW), q=list(XW), rc="x")
                if st.get("bypass"):
                    st["byp"] = list(XW)
                continue
            c = [x[0] for x in c]
            wrc, rdc, c4, c5 = 2 * c[0] + c[1], 2 * c[2] + c[3], c[4], c[5]
            oreg_next = rd_muxed(st, rdc)          # the output register samples before the edge
            eh, el = (1, 0) if c4 else v[p["wr_data"][20]]
            if wrc == 3:
                eh, el = 0, 1                     # mask 0000: nothing written
            wa = [v[n] for n in p["wr_addr"]]
            ra = [v[n] for n in p["rd_addr"]]
            if eh:   # a write may happen
                d = [v[n] for n in p["wr_data"]]
                top = num([d[16], d[17]])
                if wrc == 0:
                    place = {i: d[i] for i in range(32)}
                elif wrc == 1:
                    halves = [0, 1] if top is None else [0 if top == 0 else 1]
                    place = {}
                    for hlf in halves:
                        for i in range(16):
                            b = 16 * hlf + i
                            place[b] = d[i] if len(halves) == 1 else merge(place.get(b, d[i]), (1, 1))
                else:
                    bytes_ = [0, 1, 2, 3] if top is None else [top]
                    place = {}
                    for by in bytes_:
                        for i in range(8):
                            place[8 * by + i] = d[i] if len(bytes_) == 1 else (1, 1)
                cand = [a for a in range(256) if all((h if (a >> j) & 1 else l) for j, (h, l) in enumerate(wa))]
                sure = el == 0 and len(cand) == 1
                for a in cand:
                    old = st["mem"].get(a, XW)
                    st["mem"][a] = [place[i] if (sure and i in place) else
                                    (merge(old[i], place[i]) if i in place else old[i]) for i in range(32)]
                if st.get("bypass"):   # bypass_q <= muxed_data_in (0 outside the written part)
                    new = [place.get(i, (0, 1)) for i in range(32)]
                    st["byp"] = new if el == 0 else [merge(o, n) for o, n in zip(st["byp"], new)]
            # read-during-write of the same address (undefined for the macro): X
            if not eh:
                col = (0, 1)
            elif any(h and l for h, l in wa + ra):
                col = (1, 1)
            else:
                same = all(x == y for x, y in zip(wa, ra))
                col = ((1, 0) if el == 0 else (1, 1)) if same else (0, 1)
            st["a1"], st["col"] = ra, col
            st["sel"] = [v[p["wr_data"][24]], v[p["wr_data"][25]]]
            st["oreg"] = oreg_next
            st["q"] = st["oreg"] if c5 else rd_muxed(st, rdc)
            st["rc"] = (c[2], c[3], c5)

    # per flop (in q's order): table, reset value, index nets, SR net, EN net
    flops = []
    for t, x in q:
        tt, i0ci, _ff, rv = luts[t][x]
        flops.append((tt, rv, lut_index_nets(arr, t, x, i0ci), arr.canon(t, f"L{x}_SR"), arr.canon(t, f"L{x}_EN")))

    # the nets read between the steps (below): only their wire copies are made
    need = None
    if gen_mode != "full" and (trace is None or reads is not None):
        need = set(outs) | set(reads or ()) | set(oreg) | set(wsrc.values())
        for _tt, _rv, idx, srn, enn in flops:
            need.update(idx, (srn, enn))
        for p in rf.values():
            need.update(p["W"], p["D"], (p["en"],))
        for p in br.values():
            need.update(p["C"], p["wr_data"], p["wr_addr"], p["rd_addr"])
        for _mode, p in dmode.values():
            need.update(p["A"], p["B"], p["C"], (p["clr"],))
    gen = None if gen_mode == "0" else _seq_gen(ops, unknown, flop_of, need, {*arr.border_in, "GND", "XU"})

    flags, exp = [], []
    for inp in vecs:
        v = comb(inp)
        rf_write(v)
        if dmode:
            dsp_clock(v)
        if ireg:   # the InPass flops take the read data before the edge
            i_next = {(k, i): bst[k]["q"][i] for k, i in ireg}
        if oreg:   # the BlockRAM sees the OutPass flops, which then take the fabric values
            live = {n: v[n] for n in oreg}
            v.update(oreg)
        bram_clock(v)
        if oreg:
            v.update(live)
            oreg.update(live)
        if ireg:
            ireg.update(i_next)
        if wreg:
            wreg.update({n: v[a] for n, a in wsrc.items()})
        nq = {}
        for (key, old), (tt, rv, idx, srn, enn) in zip(q.items(), flops):
            d = _lut3(tt, [v[n] for n in idx])
            sh, sl = v[srn]
            load = (1, 1) if sh and sl else ((rv, 1 - rv) if sh else d)
            eh, el = v[enn]
            nq[key] = (1, 1) if eh and el else (load if eh else old)
        q = nq
        if partial:
            pre, v = v, comb(inp)
            if trace is not None:
                trace(len(flags), pre, v)
            e = "".join("x" if v[n][0] and v[n][1] else str(v[n][0]) for n in outs)
            flags.append(int(e.count("x") < len(e)))
            if flags[-1]:
                exp.append(e)
            continue
        ready = all(not (q[r][0] and q[r][1]) for r in regs)
        flags.append(int(ready))
        if ready:
            v = comb(inp)
            if any(v[n][0] and v[n][1] for n in outs):
                raise RuntimeError("defined flops but X at a border output")
            exp.append("".join(str(v[n][0]) for n in outs))
    return flags, exp


SETTLE = 4   # slow clocks between the load and the first vector: constants come from LUT flops (config_setup)


def stim_clocked(arr: Array, name: str, sels: dict, order: list[int], plan: dict, vecs: list[int],
                 luts: dict | None = None, partial: bool = False):
    """fastsim.Stim: config write (LUTs registered, reset values from plan), SETTLE clocks with the inputs at 0, then per
    vector: inputs, UserCLK 1, UserCLK 0 + sample (sampled once every flop is defined)."""
    from fabtest.sim.fastsim import fastsim
    if luts is None:
        luts = {t: {x: (sc.cell.XOR_TT, 0, 1, plan[t][x][2]) for x in sc.LUTS} for t in arr.lut_tiles}
    lut_bits = {t: {x: sc.cell.make_bits(tt, ff=ff, i0_from_ci=i0, reset_value=rv)
                    for x, (tt, i0, ff, rv) in luts[t].items()} for t in arr.lut_tiles}
    base = arr.stim(name, sels, order, lut_bits)
    n_cfg = int(np.argmax(base.sample))           # config-write steps (the first sample is the first vector)
    rows = [base.rows[k] for k in range(n_cfg)]
    sample = [0] * n_cfg
    nb, col0 = len(arr.border_in), base.in_names.index(arr.port(arr.border_in[0]))
    flags, exp = seq_expected(arr, sels, plan, vecs, luts, partial)
    low = base.rows[n_cfg - 1].copy()
    low[col0:col0 + nb] = 0
    high = low.copy()
    high[-1] = 1
    rows += [low, high, low] * SETTLE
    sample += [0, 0, 0] * SETTLE
    n_write, n_cfg = n_cfg, len(rows)
    for v, f in zip(vecs, flags):
        r = base.rows[n_cfg - 1].copy()
        for j in range(nb):
            r[col0 + j] = (v >> j) & 1
        r0, r1 = r.copy(), r.copy()
        r1[-1] = 1
        rows += [r0, r1, r0.copy()]
        sample += [0, 0, f]
    in_names, out_names = base.in_names, base.out_names
    dirs = pin_dirs(arr, sels)
    if dirs is not None:   # the tester's side of the pads (sim/pins.py): <pad>_EXT in, <pad>_PIN out
        top = {k: arr.port(n).removesuffix("_O_top") for k, n in
               zip(((t, p.removesuffix("_O_top")) for t, p in arr.pad_at), arr.border_in)}
        ext = {f"{q}_O_top": f"{q}_EXT" for q in top.values()}
        in_names = [ext.get(n, n) for n in in_names]
        out_names = [f"{top[k]}_PIN" for k, v in dirs.items() if v == "o"]
        rst = next((t, sels[t]["__rst"].removesuffix("_O_top")) for t in arr.io_tiles if "__rst" in sels.get(t, {}))
        sample, exp, clash = tester_drives(arr, dirs, rst, vecs, sample, exp, n_cfg)
    st = fastsim.Stim(name, in_names, np.array(rows), np.array(sample, dtype=np.uint8),
                      out_names, exp, n_load=n_cfg, n_write=n_write)
    if dirs is not None:   # for the export: the pad that turns the directions, clash of tester_drives
        st.pads = {"reset": top[rst], "clash": clash}
    return st


def tester_drives(arr, dirs: dict, rst, vecs: list[int], sample: list[int], exp: list[str], n_cfg: int):
    """(sample, expected values, clash) of a "__pin" config without the vectors in which the reset pad rst
    (W_IO tile, "A" / "B") is high: the tester then drives the driving pads' pins itself, and one wire
    cannot be driven and compared at once (at a second pulse nobody drives them). clash: those of them in which a pad drives, or may
    drive, against the tester."""
    j = arr.border_in.index(f"PAD/{arr.out_or_pad(rst[0], f'{rst[1]}_O_top')}")
    pads = [arr.border_in.index(f"PAD/{arr.out_or_pad(t, f'{p}_O_top')}") for (t, p), v in dirs.items() if v == "o"]
    sample, left, clash, it = list(sample), [], [], iter(exp)
    for k, v in enumerate(vecs):
        i = n_cfg + 3 * k + 2
        e = next(it) if sample[i] else "x" * len(pads)
        if (v >> j) & 1:
            sample[i] = 0
            if any(c != str((v >> p) & 1) for c, p in zip(e, pads)):
                clash.append(k)
        elif sample[i]:
            left.append(e)
    return sample, left, clash
