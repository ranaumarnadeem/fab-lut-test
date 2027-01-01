#!/usr/bin/env python3
"""route --opt rfproto=1: the RegFile ordered address protocol (fab_router.rf_proto_roles) on a
behavioural RegFile. Four words (two address bits on pads, the others constant), one bus for
the write and read address, all words written in 8 init vectors (rfinit roles), then the 7
protocol vectors: every write / read address bit stuck at 0 / 1 and W_en stuck at 1 must give
a definite wrong read; W_en stuck at 0 gives X only (nothing is written). No local data needed."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from fabtest.patterns.config import fab_router as fr  # noqa: E402

X = None
DATA = ("f", "n", "f", "h")   # data roles of bits 0..3 (bit 3 held: 3 bits flip)


def vectors() -> list:
    """(address, data, W_en) per vector: 8 init vectors (address j & 3, W_en 1, data j), then
    the protocol from the roles."""
    ro = fr.rf_proto_roles()
    out = [(j & 3, j % 16, 1) for j in range(8)]
    for v in range(len(ro["we"])):
        a = ro["a0"][v] | ro["a1"][v] << 1
        d = sum(ro[r][v] << k for k, r in enumerate(DATA))
        out.append((a, d, ro["we"][v]))
    return out


def run(fault=None) -> list:
    """Read data per vector (None: X) with one stuck-at: ("W" / "A", bit, value) on the write /
    read address, ("E", 0, value) on W_en."""
    mem = [X] * 4
    reads = []
    for a, d, we in vectors():
        wa, ra = a, a
        if fault and fault[0] == "W":
            wa = wa | 1 << fault[1] if fault[2] else wa & ~(1 << fault[1])
        if fault and fault[0] == "A":
            ra = ra | 1 << fault[1] if fault[2] else ra & ~(1 << fault[1])
        if fault and fault[0] == "E":
            we = fault[2]
        reads.append(mem[ra])
        if we:
            mem[wa] = d
    return reads


def ini_after_vec() -> list:
    """fill: rf_proto_ini runs after the "__vec" marker is set, and its pre-protocol values are
    the config's own vectors (stimuli.base_vectors with the marker), checked on a stub array."""
    import inspect
    import random
    from types import SimpleNamespace
    from fabtest.model import wio_model as wm
    from fabtest.sim import stimuli
    bad = []
    src = inspect.getsource(fr.fill)
    if not src.index('"__vec"') < src.index("rf_proto_ini("):
        bad.append("fill: rf_proto_ini before the __vec marker")
    tiles = ["T0", "T1"]
    ports = [(t, p) for t in tiles for p in wm.PADS_IN]
    rnd = random.Random(5)
    arr = SimpleNamespace(io_tiles=tiles, pad_at=ports, W=2, NS=32,
                          border_in=[f"PAD/{t}_{p}" for t, p in ports],
                          out_or_pad=lambda t, p: f"{t}_{p}", canon=lambda t, p: f"{t}/{p}")
    arr.vecs = [rnd.getrandbits(len(ports)) for _ in range(arr.NS)]
    q = arr.border_in[1]
    cfg = SimpleNamespace(rf_proto={q: "a0"}, mem_init={})
    sels = {"T0": {"__rst": wm.PADS_IN[0], "__rst_at": 7, "__vec": {"seed": 3}}, "T1": {}}
    fr.rf_proto_ini(arr, cfg, sels)
    t, pp = fr.pad_port(arr, q)
    bits = sels[t]["__ini"][pp]
    base = stimuli.base_vectors(arr, sels)
    want = [(base[v] >> 1) & 1 for v in range(8)] + fr.rf_proto_roles()["a0"]
    if bits != want:
        bad.append(f"rf_proto_ini with __vec: {bits} != {want}")
    if base == list(arr.vecs):
        bad.append("stub: the __vec marker does not change the vectors")
    return bad


def main() -> None:
    bad = []
    ro = fr.rf_proto_roles()
    want = {"a0": [0, 1, 0, 0, 0, 1, 0], "a1": [0, 0, 1, 0, 0, 0, 1], "we": [1, 1, 1, 0, 1, 0, 0],
            "f": [0, 1, 1, 1, 0, 0, 0], "n": [1, 0, 0, 0, 1, 1, 1], "h": [0] * 7}
    if ro != want:
        bad.append(f"roles {ro}")
    good = run()
    if any(r is X for r in good[8:]):
        bad.append("fault-free X read in the protocol")
    for f in [(p, i, v) for p in "WA" for i in range(2) for v in (0, 1)] + [("E", 0, 1)]:
        got = run(f)
        if not any(g is not X and b is not X and g != b for g, b in zip(good[8:], got[8:])):
            bad.append(f"{f}: not detected definitely")
    got = run(("E", 0, 0))
    if any(g is not X and b is not X and g != b for g, b in zip(good[8:], got[8:])) or all(b is not X for b in got):
        bad.append("W_en stuck at 0: want X only")
    bad += ini_after_vec()
    for b in bad:
        print(f"  FAIL {b}")
    print(f"test_rfproto: {'pass' if not bad else 'FAIL'}")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
