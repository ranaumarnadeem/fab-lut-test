#!/usr/bin/env python3
"""fab_router --opt fgrade=1 (patterns/config/fgrade.py) on a stand-in array: a RegFile and a
BlockRAM read from the words written earlier in the vectors, unknown where never written, and
the grade items behind a read and on its address. No local data needed."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from fabtest.patterns.config import fgrade  # noqa: E402

NS = 8
FULL = (1 << NS) - 1
X = None


def lanes(seq) -> int:
    return sum(int(b) << s for s, b in enumerate(seq))


def bits(vals, w):   # per sample integers -> per bit lane vectors
    return [lanes([(x >> i) & 1 for x in vals]) for i in range(w)]


def mux(net, *srcs):
    ins = [SimpleNamespace(kind="const", port=s, net=None) if s in ("GND", "VCC") else
           SimpleNamespace(kind="bel_output", port="O", net=s) for s in srcs]
    return SimpleNamespace(net=net, inputs=ins, sel=[0] * (len(ins) - 1).bit_length(), fan_in=len(ins), model="real")


def array(invec: dict, raw: list, muxes: dict, border_out: list, rf=None, br=None):
    """Stand-in fabric.Array: nets are their own canonical names, muxes per tile."""
    def ops(sels):
        out = list(raw)
        for t, ms in muxes.items():
            for o, m in ms.items():
                s = m.inputs[sels[t].get(o, 0)]
                out.append((m.net, "c", 0 if s.port == "GND" else FULL) if s.kind == "const" else (m.net, "b", s.net))
        return out
    return SimpleNamespace(NS=NS, FULL=FULL, invec=invec, border_out=border_out, rf_pins=rf or {},
                           bram_pins=br or {}, tiles=list(muxes), MT=lambda t: muxes[t], canon=lambda t, n: n,
                           ops=ops)


def fault_free(arr, sels, net):
    ops, loop = fgrade.order(arr, arr.ops(sels))
    v, xm = fgrade.evaluate(arr, ops, loop, fgrade.Lanes(NS, 1), {})
    x = xm.get(net, 0)
    return [X if (x >> s) & 1 else (v[net] >> s) & 1 for s in range(NS)]


def regfile(en, wadr, d0, radr):
    """RegFile r, read port A bit 0 observed at "out" through mux mt (the read or GND); the write
    data D0 through mux dt (the pad or VCC), read address bit 0 through mux at (the pad or GND)."""
    rf = {"D": ["dm", "D1", "D2", "D3"], "W": [f"W{k}" for k in range(5)], "A": ["am"] + [f"A{k}" for k in range(1, 5)],
          "B": [f"B{k}" for k in range(5)], "en": "en"}
    invec = {"en": lanes(en), "D0": lanes(d0), "D1": 0, "D2": 0, "D3": 0}
    invec.update({f"W{k}": b for k, b in enumerate(bits(wadr, 5))})
    invec.update({f"A{k}": b for k, b in enumerate(bits(radr, 5))})
    invec.update({f"B{k}": 0 for k in range(5)})
    raw = [("rd", "F", (["dm"] + rf["A"], ("r", "A", 0)))]
    muxes = {"dt": {"O": mux("dm", "D0", "VCC")}, "at": {"O": mux("am", "A0", "GND")},
             "mt": {"O": mux("out", "rd", "GND")}}
    return array(invec, raw, muxes, ["out"], rf={"r": rf})


def test_regfile():
    # writes: word 1 <- 1, 2 <- 0, 0 <- 0, 3 <- 1 at s0..s3; reads of 3 (not written yet), 1, 2, 1, 3, 2, 1, 1
    en, wadr, d0 = [1, 1, 1, 1, 0, 0, 0, 0], [1, 2, 0, 3, 0, 0, 0, 0], [1, 0, 0, 1, 0, 0, 0, 0]
    radr = [3, 1, 2, 1, 3, 2, 1, 1]
    sels = {"dt": {}, "at": {}, "mt": {}}
    arr = regfile(en, wadr, d0, radr)
    assert fault_free(arr, sels, "rd") == [X, 1, 0, 1, 1, 0, 1, 1]   # the write of a sample is seen at it
    sh = fgrade.grade(arr, sels)
    assert sh[("mt", "O", 0)] == {"t0", "t1", 0}, sh
    # address bit 0 flipped: words 2, 0, 3 not written yet at s0..s2 (unknown, not counted), then
    # 0 / 1 differences at s3..s7 with the address bit 1 (s3, s4, s6, s7) and 0 (s5)
    assert sh[("at", "O", 0)] == {"t0", "t1", 0}, sh
    # a flip of the write data shows only at later reads: never credited through the memory
    assert not sh.get(("dt", "O", 0)), sh
    # nothing written: the read is unknown in every lane and shows nothing
    arr = regfile([0] * NS, wadr, d0, radr)
    assert fault_free(arr, sels, "rd") == [X] * NS
    sh = fgrade.grade(arr, sels)
    assert not any(sh.get((t, "O", 0)) for t in ("mt", "at", "dt")), sh
    # an unknown write enable makes every later read unknown
    arr = regfile(en, wadr, d0, radr)
    del arr.invec["en"]
    assert fault_free(arr, sels, "rd") == [X] * NS


def bram(c5: int):
    p = {"wr_data": [f"wd{i}" for i in range(32)], "wr_addr": [f"wa{i}" for i in range(8)],
         "rd_addr": [f"ra{i}" for i in range(8)], "C": [f"C{j}" for j in range(6)], "rd_data": ["q0"]}
    # C0 C1 = 0 (32 bit), C2 C3 = 0, C4 = 0 (enable wr_data[20]), C5 the output register
    invec = {f"C{j}": (FULL if (j == 5 and c5) else 0) for j in range(6)}
    invec.update({n: 0 for n in p["wr_data"]})
    invec["wd20"] = lanes([1, 1, 0, 0, 1, 0, 0, 0])
    invec["wd0"] = lanes([1, 0, 0, 0, 1, 0, 0, 0])
    invec.update({f"wa{i}": b for i, b in enumerate(bits([0, 1, 0, 0, 2, 0, 0, 0], 8))})
    # reads: word 1 (not written yet), 0, 1, 0, 2 (written at the same edge: unknown), 2, 0, 1
    invec.update({f"ra{i}": b for i, b in enumerate(bits([1, 0, 1, 0, 2, 2, 0, 1], 8))})
    raw = [("q0", "Q", (["wd0"], (0, 0)))]
    return array(invec, raw, {"mt": {"O": mux("out", "q0", "GND")}}, ["out"], br={0: p})


def test_bram():
    sels = {"mt": {}}
    assert fault_free(bram(0), sels, "q0") == [X, 1, 0, 1, X, 1, 1, 0]
    assert fault_free(bram(1), sels, "q0") == [X, X, 1, 0, 1, X, 1, 1]   # one sample later
    assert fgrade.grade(bram(0), sels)[("mt", "O", 0)] == {"t0", "t1", 0}


def shared_rf(d0, adr):
    """The verifier's counterexample: one mux net (am, the pad A0 or GND) drives both the RegFile
    write address bit 0 and read address bit 0, en = 1: each sample writes word a(s) and reads it."""
    rf = {"D": ["D0", "D1", "D2", "D3"], "W": ["am"] + [f"W{k}" for k in range(1, 5)],
          "A": ["am"] + [f"A{k}" for k in range(1, 5)], "B": [f"B{k}" for k in range(5)], "en": "en"}
    invec = {"en": FULL, "D0": lanes(d0), "D1": 0, "D2": 0, "D3": 0, "A0": lanes(adr)}
    invec.update({f"{p}{k}": 0 for p in "WA" for k in range(1, 5)})
    invec.update({f"B{k}": 0 for k in range(5)})
    raw = [("rd", "F", (["D0"] + rf["A"], ("r", "A", 0)))]
    muxes = {"at": {"O": mux("am", "A0", "GND")}, "mt": {"O": mux("out", "rd", "GND")}}
    return array(invec, raw, muxes, ["out"], rf={"r": rf})


def exact_shared(d0, adr, stuck):
    """Cycle simulation of shared_rf, am stuck at `stuck` (None: fault-free): the output per sample."""
    mem = [X] * 32
    out = []
    for s in range(NS):
        a = adr[s] if stuck is None else stuck
        mem[a] = d0[s]        # en = 1: written at the edge
        out.append(mem[a])    # sampled after it: the read of the same word
    return out


def test_write_side():
    d0, adr = [1, 0, 0, 1, 1, 0, 0, 1], [0, 1, 0, 1, 1, 0, 1, 0]
    sels = {"at": {}, "mt": {}}
    arr = shared_rf(d0, adr)
    assert fault_free(arr, sels, "rd") == d0
    ff = exact_shared(d0, adr, None)
    for sa in (0, 1):   # the exact machine shows neither stuck-at of am
        assert exact_shared(d0, adr, sa) == ff
    sh = fgrade.grade(arr, sels)
    # the flip reaches the write address too: the fault-free write side is wrong, no credit
    assert not sh.get(("at", "O", 0)), sh
    assert sh[("mt", "O", 0)] == {"t0", "t1", 0}, sh   # the read itself still observed
    # BlockRAM: a mux net on write data bit 0 and read address bit 0 (C5 = 0) is not credited
    p = {"wr_data": ["dm"] + [f"wd{i}" for i in range(1, 32)], "wr_addr": [f"wa{i}" for i in range(8)],
         "rd_addr": ["dm"] + [f"ra{i}" for i in range(1, 8)], "C": [f"C{j}" for j in range(6)], "rd_data": ["q0"]}
    invec = {f"C{j}": 0 for j in range(6)}
    invec.update({f"wd{i}": 0 for i in range(1, 32)})
    invec["wd20"] = FULL
    invec["D"] = lanes([1, 0, 1, 1, 0, 0, 1, 0])
    invec.update({f"wa{i}": b for i, b in enumerate(bits([1, 0, 0, 1, 1, 0, 1, 0], 8))})
    invec.update({f"ra{i}": 0 for i in range(1, 8)})
    raw = [("q0", "Q", (["dm"], (0, 0)))]
    muxes = {"dt": {"O": mux("dm", "D", "GND")}, "mt": {"O": mux("out", "q0", "GND")}}
    sh = fgrade.grade(array(invec, raw, muxes, ["out"], br={0: p}), {"dt": {}, "mt": {}})
    assert not sh.get(("dt", "O", 0)), sh


def test_unknown_seed():
    """A constant op of an unknown seed (x_seeds, rings, XU) is unknown, as in seq_expected."""
    for attr in ("x_seeds", "rings"):
        arr = array({"P": lanes([1, 0, 1, 0, 1, 0, 1, 0])}, [("xs", "c", 0)],
                    {"mt": {"O": mux("out", "xs", "P")}}, ["out"])
        setattr(arr, attr, {"xs"})
        sels = {"mt": {}}
        assert fault_free(arr, sels, "xs") == [X] * NS
        assert not fgrade.grade(arr, sels).get(("mt", "O", 0)), attr
        sels = {"mt": {"O": 1}}   # the known source: credited, the select item needs xs known
        assert fgrade.grade(arr, sels)[("mt", "O", 1)] == {"t0", "t1"}


def main() -> int:
    test_regfile()
    test_bram()
    test_write_side()
    test_unknown_seed()
    print("test_fgrade: pass")
    return 0


if __name__ == "__main__":
    sys.exit(main())
