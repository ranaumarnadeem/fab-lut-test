#!/usr/bin/env python3
"""Router grade with memory reads (fab_router --opt fgrade=1).

fabric.grade evaluates a RegFile read (op F) and a BlockRAM read (op Q) as the write data net
when that net is already evaluated, else 0; ops() places nearly every read before its write
side, so the grade sees every read as constant 0 and no t1 item behind a read ever closes.
Here the same lane-parallel grade (one lane per sample of the config's vectors, block 0 the
fault-free array, block i + 1 mux i flipped) instead evaluates each read from the words
written earlier in the vector sequence:

  - the reads are ordered after their write side (data, write address, write enable, the
    BlockRAM C bits, the read address); a read whose write side depends on the read itself
    (a loop through the memory) reads unknown in every lane;
  - a sample sees the memory after the clock edge of its own vector (stim_clocked: inputs,
    UserCLK 1, UserCLK 0 + sample; fabric.seq_expected samples after rf_write / bram_clock):
    the last write to the read address at that sample or before;
  - the write side is the fault-free block's in every block (class Mem): an item is judged
    at the lane where the flip shows, a write shows at later lanes, so a flipped mux is
    credited through a read address (its own lane) but never through a write. Where a flip
    also reaches the write side of the memory it reads (data, write address, enable, C bits;
    with the BlockRAM output register also the read address and selects), the fault-free
    write side is wrong for that block: there every read of that memory (RegFile: that bit)
    is unknown from the first lane where such a pin differs or turns unknown;
  - the unknown seeds of ops() written as constants (XU, the undriven rings, x_seeds) are
    unknown in every lane, as in seq_expected;
  - three-valued where the two-valued grade allows: every net carries a mask of the lanes
    where it is unknown. A word never written reads unknown, as does a read with an unknown
    address and every read of a memory after a write with an unknown enable or address; a
    BlockRAM with an unknown C bit, or a read of the same address as the write of the same
    edge, reads unknown (as seq_expected). Unknown propagates pessimistically (LUT, XOR,
    majority, MULADD: any unknown input; MUX8LUT: an unknown select or the selected input).
    A border output lane that is unknown in the fault-free or the flipped block never counts
    as a difference, and an item needs a lane where its source value is known;
  - BlockRAM_1KB as seq_expected: write width C0 C1 (32 / 16 / 8 bit, half / byte from
    wr_data[17:16], 3: no write), read width C2 C3 (half / byte from wr_data[25:24] of the
    same edge), C4 write every cycle (else enable wr_data[20]), C5 output register (the read
    of the sample before; the first sample unknown). The "bypass" what-if reads unknown.

The default grade (fabric.grade) is unchanged; this module is outside what stimuli.code_key
covers (model/, bels/, stimuli.py, rtl/), so a stored fault simulation stays current. The
native router has no grade (fab_router grades in Python for both), so there is nothing to
mirror in native/router.cpp.
"""
from __future__ import annotations

from fabtest.model import fabric
from fabtest.model.fabric import GRADE_CHUNK, _lut_bits, _muladd


def read_deps(arr, op: str, a) -> list[str]:
    """Write side and read address of a read op (the nets its value depends on here)."""
    if op == "F":
        t, port, k = a[1]
        p = arr.rf_pins[t]
        return [p["D"][k], *p["W"], p["en"], *p[port]]
    k, _i = a[1]
    p = arr.bram_pins[k]
    return [*p["wr_data"], *p["wr_addr"], *p["rd_addr"], *p["C"]]


def order(arr, ops: list) -> tuple[list, set]:
    """ops (arr.ops) with every read after its write side. Returns (ops, loop_reads): the reads
    on a loop through their own memory keep no dependency and read unknown."""
    from fabtest.sim.graph import tarjan
    raw = {n: (op, a) for n, op, a in ops}
    deps = {}
    reads = []
    for n, op, a in ops:
        if op in ("F", "Q"):
            deps[n] = [p for p in read_deps(arr, op, a) if p in raw]
            reads.append(n)
        else:
            deps[n] = [p for p in fabric._deps(op, a) if p in raw]
    loop = set()
    if reads:
        comps = tarjan(sorted(raw), lambda n: deps[n])
        for c in comps:
            if len(c) > 1 or c[0] in deps[c[0]]:
                loop.update(n for n in c if raw[n][0] in ("F", "Q"))
    for n in loop:
        deps[n] = []
    out, state = [], {}
    for n0 in sorted(raw):
        if n0 in state:
            continue
        stack = [(n0, iter(deps[n0]))]
        state[n0] = 1
        while stack:
            n, it = stack[-1]
            for p in it:
                if p not in state:
                    state[p] = 1
                    stack.append((p, iter(deps[p])))
                    break
            else:
                stack.pop()
                state[n] = 2
                out.append(n)
    return [(n, *raw[n]) for n in out], loop


class Lanes:
    """Bit operations on the lane vectors: nb blocks of NS samples (bit b * NS + s)."""

    def __init__(self, NS: int, nb: int):
        self.NS, self.nb = NS, nb
        self.FULL = (1 << NS) - 1
        self.REP = sum(1 << (b * NS) for b in range(nb))
        self.ALL = self.FULL * self.REP
        self.FIRST = self.REP   # sample 0 of every block
        self._lo, self._hi = {}, {}

    def shl(self, x: int, k: int) -> int:
        """Lane s gets lane s - k of its block (0 for s < k)."""
        m = self._lo.get(k)
        if m is None:
            m = self._lo[k] = self.ALL & ~(((1 << k) - 1) * self.REP)
        return (x << k) & m

    def shr(self, x: int, k: int) -> int:
        """Lane s gets lane s + k of its block (0 for s >= NS - k)."""
        m = self._hi.get(k)
        if m is None:
            m = self._hi[k] = (self.FULL >> k) * self.REP
        return (x >> k) & m

    def after(self, x: int) -> int:
        """Lanes at or after a lane of x in the same block (prefix OR)."""
        k = 1
        while k < self.NS and x:
            x |= self.shl(x, k)
            k *= 2
        return x

    def spread(self, x: int) -> int:
        """Every lane of each block that has a lane of x."""
        k = 1
        while k < self.NS and x:
            x |= self.shl(x, k) | self.shr(x, k)
            k *= 2
        return x

    def hold(self, w: int, val: int, kn: int) -> tuple[int, int, int]:
        """Memory bit written at the lanes w (value val, known kn, both within w): per lane the
        last write at that sample or before in its block -> (written, value, known)."""
        k = 1
        while k < self.NS:
            nw = ~w
            val |= self.shl(val, k) & nw
            kn |= self.shl(kn, k) & nw
            w |= self.shl(w, k)
            k *= 2
        return w, val, kn


def addrs(bits: list[int], mask: int) -> dict:
    """Address -> lanes of mask where the address bits (LSB first) give it (empty ones left out)."""
    out = {0: mask} if mask else {}
    for i, b in enumerate(bits):
        nxt = {}
        for a, m in out.items():
            m1 = m & b
            m0 = m & ~b
            if m1:
                nxt[a | (1 << i)] = m1
            if m0:
                nxt[a] = m0
        out = nxt
    return out


class Mem:
    """The reads of one grade pass, from the values and unknown masks so far (v, xm).

    The write side (data, write address, enable, C bits) is taken from the fault-free block in
    every block (module doc), computed on one block of lanes and copied to all. The read
    address is per block (it acts in its own lane); a BlockRAM with the output register (C5)
    acts one lane later, so there the read address and the half / byte selects are the
    fault-free ones too."""

    def __init__(self, arr, L: Lanes, v: dict, xm: dict):
        self.arr, self.L, self.v, self.xm = arr, L, v, xm
        self.L1 = Lanes(L.NS, 1)
        self.c: dict = {}

    def val(self, n: str) -> tuple[int, int]:
        """(value, unknown) of a net in every block."""
        r = self.v.get(n)
        return (0, self.L.ALL) if r is None else (r, self.xm.get(n, 0))

    def base(self, n: str) -> tuple[int, int]:
        """(value, unknown) of a net in the fault-free block (one block of lanes)."""
        r = self.v.get(n)
        F = self.L.FULL
        return (0, F) if r is None else (r & F, self.xm.get(n, 0) & F)

    def bc(self, x: int) -> int:
        """One block of lanes -> the same in every block."""
        return x * self.L.REP

    def read(self, op: str, a) -> tuple[int, int]:
        return self._rf(*a[1]) if op == "F" else self._bram(*a[1])

    def _flipped(self, key, pins: list) -> int:
        """Lanes of the flipped blocks (not block 0) at or after a lane where one of pins differs
        from the fault-free block, or is unknown there while known in the fault-free block (a
        lane unknown in the fault-free block is already unknown in the fault-free write side)."""
        r = self.c.get(key)
        if r is None:
            L = self.L
            t = 0
            for n in pins:
                val, x = self.val(n)
                b, bx = self.base(n)
                t |= ((val ^ self.bc(b)) | x) & ~self.bc(bx)
            r = self.c[key] = L.after(t & L.ALL & ~L.FULL)
        return r

    def _lookup(self, ra: list, rx: int, entry) -> tuple[int, int]:
        """Read at the per-block address bits ra (unknown in the lanes rx): entry(a) -> (lanes
        written with a known value, value) in every block, None for a word never written.
        Returns (value, known)."""
        val = kn = 0
        for a, m in addrs(ra, self.L.ALL & ~rx).items():
            e = entry(a)
            if e is not None:
                val |= m & e[1]
                kn |= m & e[0]
        return val, kn

    # ---------------------------------------------------------------- RegFile 32 x 4

    def _rf_write(self, t):
        key = ("rfw", t)
        r = self.c.get(key)
        if r is None:
            L1, p = self.L1, self.arr.rf_pins[t]
            en, enx = self.base(p["en"])
            w = [self.base(n) for n in p["W"]]
            wx = 0
            for _b, x in w:
                wx |= x
            sure = en & ~enx & ~wx & L1.ALL
            r = self.c[key] = (addrs([b for b, _x in w], sure), self.bc(L1.after(enx | (en & wx))))
        return r

    def _rf_entry(self, t, k: int, a: int):
        key = ("rfe", t, k, a)
        if key not in self.c:
            wl = self._rf_write(t)[0].get(a, 0)
            if not wl:
                self.c[key] = None
            else:
                d, dx = self.base(self.arr.rf_pins[t]["D"][k])
                h, vv, kk = self.L1.hold(wl, wl & d, wl & ~dx)
                self.c[key] = (self.bc(h & kk), self.bc(vv & h & kk))
        return self.c[key]

    def _rf(self, t, port: str, k: int) -> tuple[int, int]:
        key = ("rf", t, port, k)
        r = self.c.get(key)
        if r is not None:
            return r
        ra = [self.val(n) for n in self.arr.rf_pins[t][port]]
        rx = 0
        for _b, x in ra:
            rx |= x
        val, kn = self._lookup([b for b, _x in ra], rx, lambda a: self._rf_entry(t, k, a))
        kn &= ~self._rf_write(t)[1]
        p = self.arr.rf_pins[t]
        kn &= ~self._flipped(("rff", t, k), [p["D"][k], *p["W"], p["en"]])
        r = self.c[key] = (val & kn, self.L.ALL & ~kn)
        return r

    # ---------------------------------------------------------------- BlockRAM_1KB 256 x 32

    def _bram_state(self, k):
        key = ("bw", k)
        r = self.c.get(key)
        if r is not None:
            return r
        L1, p = self.L1, self.arr.bram_pins[k]
        A = L1.ALL
        c = [self.base(n) for n in p["C"]]
        cx = 0
        for _b, x in c:
            cx |= x
        c0, c1, c2, c3, c4, c5 = (b for b, _x in c)
        d = [self.base(n) for n in p["wr_data"]]
        w = [self.base(n) for n in p["wr_addr"]]
        wx = 0
        for _b, x in w:
            wx |= x
        nowr = c0 & c1                               # write width 3: nothing written
        en = (c4 | d[20][0]) & ~nowr & A
        enx = ~c4 & d[20][1] & ~nowr & A
        m0, m1, m2 = ~c0 & ~c1 & A, ~c0 & c1 & A, c0 & ~c1 & A
        topx = (m1 | m2) & (d[16][1] | d[17][1])     # half / byte of a 16 / 8 bit write unknown
        bad = L1.spread(cx)                          # an unknown C bit: every read unknown
        if p.get("bypass"):
            bad = A
        taint = L1.after(enx | (en & (wx | topx))) | bad
        sure = en & ~enx & ~wx & ~topx & A
        hi = d[16][0] | d[17][0]                     # 16 bit: the half
        by = [~d[16][0] & ~d[17][0], d[16][0] & ~d[17][0], ~d[16][0] & d[17][0], d[16][0] & d[17][0]]
        place = []                                   # per memory bit: (lanes it is written, data, unknown)
        for j in range(32):
            i16, i8 = j % 16, j % 8
            pl = m0 | (m1 & (hi if j >= 16 else ~hi)) | (m2 & by[j // 8])
            dv = (m0 & d[j][0]) | (m1 & d[i16][0]) | (m2 & d[i8][0])
            dx = (m0 & d[j][1]) | (m1 & d[i16][1]) | (m2 & d[i8][1])
            place.append((pl & A, dv, dx))
        reg = c5 & A
        if reg:   # the output register: the read side of the fault-free block (class doc)
            ra = [(self.bc(b), self.bc(x)) for b, x in (self.base(n) for n in p["rd_addr"])]
            sel = tuple((self.bc(b), self.bc(x)) for b, x in (self.base(p["wr_data"][j]) for j in (24, 25)))
        else:
            ra = [self.val(n) for n in p["rd_addr"]]
            sel = (self.val(p["wr_data"][24]), self.val(p["wr_data"][25]))
        rx = 0
        for _b, x in ra:
            rx |= x
        enb = self.bc(en)
        same = enb & ~self.bc(wx) & ~rx              # a read of the address written at the same edge
        for (b1, _x1), (b2, _x2) in zip(w, ra):
            same &= ~(self.bc(b1) ^ b2)
        r = self.c[key] = {"wa": addrs([b for b, _x in w], sure), "ra": [b for b, _x in ra], "rx": rx,
                           "place": place, "taint": self.bc(taint) | (enb & (rx | self.bc(wx))) | same,
                           "rdc": tuple(self.bc(x) for x in (~c2 & ~c3 & A, ~c2 & c3 & A, c2 & ~c3 & A, c2 & c3 & A)),
                           "c5": self.bc(reg), "sel": sel}
        return r

    def _bram_entry(self, k, j: int, a: int):
        key = ("be", k, j, a)
        if key not in self.c:
            st = self._bram_state(k)
            pl, dv, dx = st["place"][j]
            wl = st["wa"].get(a, 0) & pl
            if not wl:
                self.c[key] = None
            else:
                h, vv, kk = self.L1.hold(wl, wl & dv, wl & ~dx)
                self.c[key] = (self.bc(h & kk), self.bc(vv & h & kk))
        return self.c[key]

    def _dout(self, k, j: int) -> tuple[int, int]:
        """Memory bit j at the read address after each edge (value, unknown)."""
        key = ("bd", k, j)
        r = self.c.get(key)
        if r is None:
            st = self._bram_state(k)
            val, kn = self._lookup(st["ra"], st["rx"], lambda a: self._bram_entry(k, j, a))
            kn &= ~st["taint"]
            r = self.c[key] = (val & kn, self.L.ALL & ~kn)
        return r

    def _bram(self, k, i: int) -> tuple[int, int]:
        key = ("bq", k, i)
        r = self.c.get(key)
        if r is not None:
            return r
        L, st = self.L, self._bram_state(k)
        A = L.ALL
        r0, r1, r2, r3 = st["rdc"]
        (s0, s0x), (s1, s1x) = st["sel"]
        v0, x0 = self._dout(k, i)
        if i >= 16:
            val, x = v0, x0
        else:
            vh, xh = self._dout(k, 16 + i)
            plain = r0 | r3 | (r2 if i >= 8 else 0)
            val = (plain & v0) | (r1 & ((s0 & vh) | (~s0 & v0)))
            x = (plain & x0) | (r1 & (s0x | (s0 & xh) | (~s0 & x0)))
            if i < 8:
                by = [self._dout(k, 8 * b + i) for b in range(4)]
                sel = [~s0 & ~s1, s0 & ~s1, ~s0 & s1, s0 & s1]
                for b in range(4):
                    val |= r2 & sel[b] & by[b][0]
                    x |= r2 & ((sel[b] & by[b][1]) | s0x | s1x)
        p = self.arr.bram_pins[k]
        x |= self._flipped(("bf", k), [*p["wr_data"], *p["wr_addr"], *p["C"],
                                       *(p["rd_addr"] if st["c5"] else ())])
        x &= A
        val &= A & ~x
        c5 = st["c5"]
        if c5:   # output register: the read of the sample before, unknown at the first sample
            val = (c5 & L.shl(val, 1)) | (~c5 & val)
            x = (c5 & (L.shl(x, 1) | L.FIRST)) | (~c5 & x)
            x &= A
            val &= A & ~x
        r = self.c[key] = (val, x)
        return r


def grade(arr, sels: dict, only: list | None = None) -> dict:
    """fabric.grade with the reads of the memories (module doc). Each chunk evaluates only the
    forward cone of its flipped nets; every other net is the fault-free value in every block
    (FABTEST_GRADE_CONE=0: every net, as before; =check: both, compared)."""
    import os
    ops0, outs = fabric.grade_ops(arr, sels)
    vals = {n for n, _, _ in ops0}
    muxes = [(t, o) for t in arr.tiles for o, m in arr.MT(t).items() if arr.canon(t, m.net) in vals] \
        if only is None else only
    ops, loop = order(arr, ops0)
    mode = os.environ.get("FABTEST_GRADE_CONE", "1")
    ctx = None
    todo = muxes
    if mode != "0":
        bv, bx = evaluate(arr, ops, loop, Lanes(arr.NS, 1), {})
        cons = consumers(arr, ops)
        ctx = (bv, bx, cons)
        # a mux whose output reaches no border output shows nothing; the rest in the ops' order,
        # so that a chunk's cones overlap
        pred: dict = {}
        for p, qs in cons.items():
            for q in qs:
                pred.setdefault(q, []).append(p)
        reach, stack = set(outs), list(outs)
        while stack:
            for p in pred.get(stack.pop(), ()):
                if p not in reach:
                    reach.add(p)
                    stack.append(p)
        pos = {n: i for i, (n, _, _) in enumerate(ops)}
        net = {m: arr.canon(m[0], arr.MT(m[0])[m[1]].net) for m in muxes}
        todo = sorted((m for m in muxes if net[m] in reach), key=lambda m: pos.get(net[m], -1))
    shown = {}
    chunks = [todo[c0:c0 + GRADE_CHUNK] for c0 in range(0, len(todo), GRADE_CHUNK)]
    for part in fabric.chunk_map(grade_chunk, arr, sels, chunks, ops, loop, ctx):   # in order (FABTEST_GRADE_JOBS)
        shown.update(part)
    if ctx is not None:   # the keys in the order of the full grade
        rank = {m: i for i, m in enumerate(muxes)}
        shown = dict(sorted(shown.items(), key=lambda kv: rank[kv[0][:2]]))
    if mode == "check":
        full = {}
        for part in fabric.chunk_map(grade_chunk, arr, sels,
                                     [muxes[c0:c0 + GRADE_CHUNK] for c0 in range(0, len(muxes), GRADE_CHUNK)],
                                     ops, loop, None):
            full.update(part)
        if full != shown or list(full) != list(shown):
            raise SystemExit("fgrade: the cone-restricted grade differs from the full grade")
    return shown


def consumers(arr, ops: list) -> dict:
    """Net -> the ops that read it in evaluate (a memory read reads every pin of its memory)."""
    cons: dict = {}
    for n, op, a in ops:
        if op == "F":
            p = arr.rf_pins[a[1][0]]
            deps = [q for v in p.values() for q in (v if isinstance(v, (list, tuple)) else [v])]
        elif op == "Q":
            p = arr.bram_pins[a[1][0]]
            deps = [q for v in p.values() for q in (v if isinstance(v, (list, tuple)) else [v])]
        else:
            deps = []
        deps = list(deps) + list(fabric._deps(op, a))
        for q in deps:
            cons.setdefault(q, []).append(n)
    return cons


class _Rep(dict):
    """Values of the nets a chunk does not evaluate: the fault-free value in every block."""

    def __init__(self, base: dict, rep: int, dflt):
        super().__init__()
        self.b, self.rep, self.dflt = base, rep, dflt

    def __missing__(self, k):
        r = self.b[k] * self.rep
        self[k] = r
        return r

    def get(self, k, d=None):
        if k in self:
            return dict.__getitem__(self, k)
        if k in self.b:
            return self.__missing__(k)
        return self.dflt if d is None else d


def evaluate(arr, ops: list, loop: set, L: Lanes, flip: dict, base=None, cone=None) -> tuple[dict, dict]:
    """Values and unknown masks of every net (lanes of L), mux outputs flipped as flip. With
    base (fault-free values and masks, one block) and cone, only the ops in cone are evaluated."""
    ALL = L.ALL
    if cone is None:
        v = {n: val * L.REP for n, val in arr.invec.items()}
        xm: dict = {}
    else:
        v, xm = _Rep(base[0], L.REP, None), _Rep(base[1], L.REP, 0)
    mem = Mem(arr, L, v, xm)
    mc: dict = {}
    unknown = set(getattr(arr, "rings", ())) | {"XU"} | set(getattr(arr, "x_seeds", ()))   # as seq_expected
    for n, op, a in ops:
        if cone is not None and n not in cone:
            continue
        x = 0
        if op == "b" or op == "r":   # r: W_IO register, the pad itself (two-valued grade)
            r = v[a]
            x = xm.get(a, 0)
        elif op == "M":
            key = tuple(a[0])
            if key not in mc:
                kx = 0
                for p in key:
                    kx |= xm.get(p, 0)
                mc[key] = (_muladd([v[p] for p in key], L.NS * L.nb), kx)
            r, x = mc[key][0][a[1]], mc[key][1]
        elif op == "Mb":   # the bit alone (route --opt dsppass=2)
            r = fabric._muladd_bit(lambda p: v[p], a, L.NS * L.nb)
            for j in fabric.MBIT[a[1]]:
                x |= xm.get(a[0][j], 0)
        elif op in ("F", "Q"):
            r, x = (0, ALL) if n in loop else mem.read(op, a)
        elif op == "l":
            r = _lut_bits(a[1], [v[q] for q in a[0]], ALL)
            for q in a[0]:
                x |= xm.get(q, 0)
        elif op == "c":
            r = ALL if a else 0
            if n in unknown:
                x = ALL
        elif op == "n":
            r = ~v[a] & ALL
            x = xm.get(a, 0)
        elif op == "x":
            r = v[a[0]] ^ v[a[1]] ^ v[a[2]] ^ v[a[3]]
            x = xm.get(a[0], 0) | xm.get(a[1], 0) | xm.get(a[2], 0) | xm.get(a[3], 0)
        elif op == "m":
            p, q, s = v[a[0]], v[a[1]], v[a[2]]
            r = (p & q) | (p & s) | (q & s)
            x = xm.get(a[0], 0) | xm.get(a[1], 0) | xm.get(a[2], 0)
        else:
            p, q, s = v[a[0]], v[a[1]], v[a[2]]
            r = (s & q) | (~s & ALL & p)
            xs = xm.get(a[2], 0)
            xp, xq = xm.get(a[0], 0), xm.get(a[1], 0)
            if xs or xp or xq:
                x = xs | (s & xq) | (~s & xp)
        f = flip.get(n)
        if f:
            r ^= f
        v[n] = r
        if x or cone is not None:   # in a cone the mask is stored even when 0 (not the base's)
            xm[n] = x & ALL
    return v, xm


def grade_chunk(arr, sels: dict, only: list, ops: list, loop: set, ctx=None) -> dict:
    """fabric.grade_chunk on the reordered ops, with the unknown masks (module doc). ctx:
    (fault-free values, masks, consumers) for the cone-restricted evaluation."""
    muxes = only
    NS, FULL = arr.NS, arr.FULL
    L = Lanes(NS, len(muxes) + 1)
    REP, ALL = L.REP, L.ALL
    flip = {}
    for i, (t, o) in enumerate(muxes):
        n = arr.canon(t, arr.MT(t)[o].net)
        flip[n] = flip.get(n, 0) | (FULL << ((i + 1) * NS))
    cone = None
    if ctx is not None:
        cons = ctx[2]
        cone = set(flip)
        stack = list(flip)
        while stack:
            for q in cons.get(stack.pop(), ()):
                if q not in cone:
                    cone.add(q)
                    stack.append(q)
        v, xm = evaluate(arr, ops, loop, L, flip, base=ctx[:2], cone=cone)
    else:
        v, xm = evaluate(arr, ops, loop, L, flip)
    diff = 0
    for n in fabric.grade_ops(arr, sels)[1]:
        if cone is not None and n not in cone:
            continue   # the fault-free value in every block: no difference
        w = v[n]
        x = xm.get(n, 0)
        diff |= (w ^ ((w & FULL) * REP)) & ~(x | ((x & FULL) * REP)) & ALL
    shown = {}
    for i, (t, o) in enumerate(muxes):
        ob = (diff >> ((i + 1) * NS)) & FULL
        if not ob:
            continue
        m = arr.MT(t)[o]
        k = sels[t].get(o, 0) if m.model != "direct" else 0
        s = m.inputs[k]

        def val(src):
            if src.kind == "const":
                return (0 if src.port.startswith("GND") else FULL), 0
            n = arr.canon(t, src.net)
            return v[n] & FULL, xm.get(n, 0) & FULL
        a, ax = val(s)
        known = ob & ~ax
        items = set()
        if known & ~a & FULL:
            items.add("t0")
        if known & a:
            items.add("t1")
        for b in range(len(m.sel)):
            k2 = k ^ (1 << b)
            if k2 < m.fan_in:
                a2, a2x = val(m.inputs[k2])
                if known & ~a2x & (a ^ a2):
                    items.add(b)
        shown[(t, o, k)] = items
    return shown
