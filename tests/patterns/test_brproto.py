#!/usr/bin/env python3
"""route --opt brproto=1: the BlockRAM ordered address protocol (fab_router.br_proto_roles) on a
behavioural BlockRAM. Eight words (bit 0 and two address bits on pads, the others constant),
write address (bb, ba0, ba1), read address (NOT bb, ba0, ba1), C4 = 1 (a write every vector), a
read of the word written in the same vector X (the macro's read-during-write), all words written
in 8 init vectors (BR_INIT), then the 7 protocol vectors: every write / read stuck-at on the two
protocol bits must give a definite wrong read; bit 0 stuck-at gives X only (as without the
protocol). Also the role pad selection (br_fits / br_take) and rf_proto_ini with BlockRAM roles.
No local data needed."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from fabtest.patterns.config import fab_router as fr  # noqa: E402

X = None


def vectors() -> list:
    """(bb, ba0, ba1, even data, odd data) per vector: 8 init vectors, then the protocol."""
    n = fr.MEM_INIT_N
    ini = {r: fr.lin_role(m, n) for r, m in fr.BR_INIT.items()}
    ro = fr.br_proto_roles()
    out = []
    for src in (ini, ro):
        for v in range(len(src["bb"])):
            out.append(tuple(src[r][v] for r in ("bb", "ba0", "ba1", "bf", "bn")))
    return out


def run(fault=None) -> list:
    """Read data (even, odd) per vector (None: X) with one stuck-at ("W" / "R", bit 0..2, value)
    on the write / read address bits (bit 0 = bb, 1 = ba0, 2 = ba1)."""
    mem = [X] * 8
    reads = []
    for bb, a0, a1, e, o in vectors():
        wa = bb | a0 << 1 | a1 << 2
        ra = (1 - bb) | a0 << 1 | a1 << 2
        if fault and fault[0] == "W":
            wa = wa | 1 << fault[1] if fault[2] else wa & ~(1 << fault[1])
        if fault and fault[0] == "R":
            ra = ra | 1 << fault[1] if fault[2] else ra & ~(1 << fault[1])
        reads.append(X if ra == wa else mem[ra])
        mem[wa] = (e, o)
    return reads


def ini_stub() -> list:
    """rf_proto_ini on a stub array: a BlockRAM role pad gets its init values, then its role."""
    import random
    from types import SimpleNamespace
    from fabtest.model import wio_model as wm
    bad = []
    tiles = ["T0", "T1", "T2"]
    ports = [(t, p) for t in tiles for p in wm.PADS_IN]
    rnd = random.Random(7)
    arr = SimpleNamespace(io_tiles=tiles, pad_at=ports, W=2, NS=32,
                          border_in=[f"PAD/{t}_{p}" for t, p in ports],
                          out_or_pad=lambda t, p: f"{t}_{p}", canon=lambda t, p: f"{t}/{p}")
    arr.vecs = [rnd.getrandbits(len(ports)) for _ in range(arr.NS)]
    q, r = arr.border_in[1], arr.border_in[2]
    cfg = SimpleNamespace(rf_proto={}, mem_init={})
    fr.br_take(cfg, q, "bb")
    cfg.rf_proto[r] = "a0"   # a RegFile role pad: shared as ba0 (same values), not as bb or ba1
    w = arr.border_in[4]
    cfg.rf_proto[w] = "we"
    got = [fr.br_fits(cfg, [q, r, w], x) for x in ("bb", "ba0", "ba1")]
    if got != [[q], [r], []]:
        bad.append(f"br_fits: {got}")
    fr.br_take(cfg, r, "ba0")
    if cfg.rf_proto[r] != "a0" or cfg.mem_init[r] != fr.lin_role(2, 8):
        bad.append("br_take on a RegFile role pad")
    cfg.mem_init[arr.border_in[3]] = [0] * 8   # init values of another role: not offered
    if fr.br_fits(cfg, [arr.border_in[3]], "bf"):
        bad.append("br_fits offers a pad with other init values")
    del cfg.mem_init[arr.border_in[3]]
    sels = {"T0": {"__rst": wm.PADS_IN[0], "__rst_at": 7}, "T1": {}, "T2": {}}
    fr.rf_proto_ini(arr, cfg, sels)
    t, pp = fr.pad_port(arr, q)
    want = fr.lin_role(1, 8) + fr.br_proto_roles()["bb"]
    if sels[t]["__ini"][pp] != want:
        bad.append(f"rf_proto_ini bb: {sels[t]['__ini'][pp]} != {want}")
    t, pp = fr.pad_port(arr, r)
    if sels[t]["__ini"][pp][8:] != fr.rf_proto_roles()["a0"]:
        bad.append("rf_proto_ini: the RegFile role changed")
    return bad


def main() -> None:
    bad = []
    ro = fr.br_proto_roles()
    want = {"bb": [0, 0, 0, 1, 0, 1, 1], "ba0": [0, 1, 0, 0, 0, 1, 0], "ba1": [0, 0, 1, 0, 0, 0, 1],
            "bf": [0, 1, 1, 1, 0, 0, 0], "bn": [1, 0, 0, 0, 1, 1, 1]}
    if ro != want:
        bad.append(f"roles {ro}")
    if set(ro) & set(fr.rf_proto_roles()):
        bad.append("BlockRAM role names overlap the RegFile ones")
    n = fr.MEM_INIT_N
    words = {sum(fr.lin_role(fr.BR_INIT[r], n)[j] << b for b, r in enumerate(("bb", "ba0", "ba1"))) for j in range(n)}
    if len(words) != 8:
        bad.append(f"init writes {len(words)} words, want 8")
    good = run()
    if any(r is X for r in good[n:]):
        bad.append("fault-free X read in the protocol")
    for f in [(p, i, v) for p in "WR" for i in (1, 2) for v in (0, 1)]:
        got = run(f)
        if not any(g is not X and b is not X and g != b for g, b in zip(good[n:], got[n:])):
            bad.append(f"{f}: not detected definitely")
    for f in [(p, 0, v) for p in "WR" for v in (0, 1)]:   # bit 0: X only, never a wrong definite read
        got = run(f)
        if any(g is not X and b is not X and g != b for g, b in zip(good[n:], got[n:])):
            bad.append(f"{f}: bit 0 gives a definite difference (model changed?)")
    bad += ini_stub()
    for b in bad:
        print(f"  FAIL {b}")
    print(f"test_brproto: {'pass' if not bad else 'FAIL'}")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
