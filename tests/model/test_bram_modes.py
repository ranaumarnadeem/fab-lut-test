#!/usr/bin/env python3
"""route --opt brc: the BlockRAM mode pins C0..C5 change while the config runs. On a stand-in array
with every BlockRAM pin on a pad, seq_expected is compared with a plain two-valued BlockRAM on random
vectors, before the clock edge (the read width and output register selects act without a clock) and
after it. Also the configs that get the options (pass_config). No local data needed."""
from __future__ import annotations

import os
import random
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from fabtest.model import fabric  # noqa: E402
from fabtest.patterns.config import lutmodes  # noqa: E402

PINS = {"C": [f"C{i}" for i in range(6)], "wr_data": [f"D{i}" for i in range(32)],
        "wr_addr": [f"W{i}" for i in range(8)], "rd_addr": [f"R{i}" for i in range(8)]}
ALL = [n for p in PINS.values() for n in p]
OUT = [f"q{i}" for i in range(32)]


def stand_in():
    ops = [(n, "Q", ([f"D{i}"], ("k", i))) for i, n in enumerate(OUT)]
    return SimpleNamespace(lut_tiles=[], border_in=ALL, border_out=OUT, bram_pins={"k": PINS},
                           ops=lambda sels, luts=None: list(ops), canon=lambda t, n: n)


class Ram:
    """The BlockRAM's RTL, two-valued, None where it is unknown."""

    def __init__(self):
        self.mem, self.word, self.sel, self.oreg = {}, [None] * 32, (0, 0), [None] * 32

    def muxed(self, c):
        w, s = list(self.word), self.sel[0] + 2 * self.sel[1]
        rdc = 2 * c[2] + c[3]
        if rdc == 1:
            w[:16] = self.word[16 * self.sel[0]:][:16]
        elif rdc == 2:
            w[:8] = self.word[8 * s:][:8]
        return w

    def out(self, c):
        return self.oreg if c[5] else self.muxed(c)

    def clock(self, v):
        c, d = v["C"], v["wr_data"]
        self.oreg = self.muxed(c)
        wa, ra = (sum(b << j for j, b in enumerate(v[k])) for k in ("wr_addr", "rd_addr"))
        wrc, top = 2 * c[0] + c[1], d[16] + 2 * d[17]
        write = c[4] or d[20]
        if write and wrc < 3:
            at, n = [(0, 32), (16 * (top > 0), 16), (8 * top, 8)][wrc]
            word = self.mem.setdefault(wa, [None] * 32)
            word[at:at + n] = d[:n]
        self.word = list(self.mem.get(ra, [None] * 32)) if not (write and wrc < 3 and wa == ra) else [None] * 32
        self.sel = (d[24], d[25])


def modes(mode: str, seed: int) -> None:
    rnd = random.Random(seed)
    vecs, plain, c = [], [], [0, 0, 0, 0, 1, 0]
    for k in range(400):
        if k > 40:   # one mode pin changes, never to the unused codes 3
            j = rnd.randrange(6)
            n = [b ^ (i == j) for i, b in enumerate(c)]
            c = n if n[0] + n[1] < 2 and n[2] + n[3] < 2 else c
        v = {"C": list(c), "wr_data": [rnd.getrandbits(1) for _ in range(32)]}
        for a in ("wr_addr", "rd_addr"):   # eight words
            v[a] = [rnd.getrandbits(1) if i < 3 else 0 for i in range(8)]
        if k < 8:   # every word written once
            v["wr_addr"] = [k >> i & 1 for i in range(8)]
        plain.append(v)
        vecs.append(sum(b << i for i, b in enumerate([b for p in PINS for b in v[p]])))
    seen = []
    old = os.environ.get("FABTEST_SEQ_GEN")
    os.environ["FABTEST_SEQ_GEN"] = mode
    try:
        fabric.seq_expected(stand_in(), {}, None, vecs, {}, partial=True, reads=OUT,
                            trace=lambda k, a, b: seen.append([[x[n] for n in OUT] for x in (a, b)]))
    finally:
        if old is None:
            os.environ.pop("FABTEST_SEQ_GEN", None)
        else:
            os.environ["FABTEST_SEQ_GEN"] = old
    ram, known, same = Ram(), 0, 0
    for k, v in enumerate(plain):
        before = list(ram.out(v["C"]))
        ram.clock(v)
        for when, want, got in zip(("before", "after"), (before, ram.out(v["C"])), seen[k]):
            for i, (w, g) in enumerate(zip(want, got)):
                if g != (1, 1):
                    assert w is not None and g == (w, 1 - w), (mode, k, when, i, w, g)
                known += w is not None
                same += g != (1, 1)
    assert same > 0.95 * known > 0, (mode, same, known)   # the model is not X where the BlockRAM is not


def configs() -> None:
    old = lutmodes._opt
    try:
        for opts, want in (({}, []), ({"passreg": 4, "passoff": 2}, [1, 5, 9]), ({"passreg": 4}, [3, 7, 11])):
            lutmodes._opt = lambda k, d=0, o=opts: o.get(k, d)
            assert [b for b in range(12) if lutmodes.pass_config(b)] == want, opts
    finally:
        lutmodes._opt = old


def main() -> None:
    for mode in ("0", "1", "check"):
        for seed in (1, 2):
            modes(mode, seed)
    configs()
    print("test_bram_modes: PASS")


if __name__ == "__main__":
    main()
