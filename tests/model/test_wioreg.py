#!/usr/bin/env python3
"""route --opt wioreg: the W_IO registered pad inputs A_Q / B_Q as op r in the model
(model/fabric.py). On a stand-in array: seq_expected keeps the pad of the edge before (X until
the first edge), the generated step equals the interpreted one, the two-valued model reads the
pad, and _deps keeps the pad as the only input. The router's grade cache keeps the grades of a
config with and without the option apart, --opt launch=1 counts only what a flop drives, and with
memq=1 a memory pin's route starts at the pad's input flop. No local data needed."""
from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from fabtest.model import fabric  # noqa: E402

X = (1, 1)


def stand_in():
    ops = [("Q0", "r", "P0"), ("out", "b", "Q0"), ("out2", "n", "Q0"), ("out3", "b", "P1")]
    return SimpleNamespace(lut_tiles=[], border_in=["P0", "P1"], border_out=["out", "out2", "out3"],
                           ops=lambda sels, luts=None: list(ops), canon=lambda t, n: n)


def run(mode: str, vecs: list[int]):
    old = os.environ.get("FABTEST_SEQ_GEN")
    os.environ["FABTEST_SEQ_GEN"] = mode
    pre, post = [], []
    try:
        arr = stand_in()
        flags, exp = fabric.seq_expected(arr, {}, None, vecs, {}, partial=True,
                                         trace=lambda k, a, b: (pre.append(a["out"]), post.append(b["out"])),
                                         reads=arr.border_out)
    finally:
        if old is None:
            os.environ.pop("FABTEST_SEQ_GEN", None)
        else:
            os.environ["FABTEST_SEQ_GEN"] = old
    return flags, exp, pre, post


def main() -> None:
    vecs = [1, 0, 0, 3, 1, 2]
    p0 = [v & 1 for v in vecs]
    for mode in ("0", "1", "check"):
        flags, exp, pre, post = run(mode, vecs)
        # before the edge: X at the first vector, then the pad of the vector before
        assert pre[0] == X, (mode, pre)
        assert [h for h, _l in pre[1:]] == p0[:-1], (mode, pre)
        # sampled after the edge (inputs unchanged): the vector's own pad
        assert [h for h, _l in post] == p0 and all(h != l for h, l in post), (mode, post)
        assert flags == [1] * len(vecs), (mode, flags)
        assert exp == [f"{b}{1 - b}{(v >> 1) & 1}" for b, v in zip(p0, vecs)], (mode, exp)
    # two-valued model (router): the pad itself
    arr = SimpleNamespace(invec={"P0": 0b1010, "P1": 0}, FULL=0b1111)
    v = fabric.Array.run(arr, stand_in().ops({}))
    assert v["out"] == 0b1010 and v["out2"] == 0b0101, v
    # dependencies: the pad only (no loop through the register, controllability from the pad)
    assert fabric._deps("r", "P0") == ["P0"]
    # grade cache: a config of a pass without the option is graded again in a pass that has it
    from fabtest.patterns.config import fab_router as fr
    key = [fr._grade_cache(SimpleNamespace(name="stand_in", n_rand=1, wq=wq, tn=str), {"t": {"m": 1}})[0]
           for wq in (False, True, False)]
    assert key[0] == key[2] != key[1], key
    # --opt launch=1: a mux fed by a flop counts (also with a pad beside it), one fed by pads does not
    lops = [("Q0", "r", "P0"), ("L", "q", None), ("a", "b", "Q0"), ("b", "b", "P1"), ("c", "x", ["b", "L"]),
            ("d", "x", ["b", "P0"]), ("k", "l", (["L"], 0xFFFF)), ("e", "b", "k")]
    arr = SimpleNamespace(tiles=["t"], lut_tiles=[], tn=str, canon=lambda t, n: n, ops=lambda sels, luts=None: lops,
                          MT=lambda t: {o: SimpleNamespace(net=o) for o in "abcde"})
    got = fr.launched(arr, {"t": {}}, {("t", o, 0): {1} for o in "abcde"})
    assert [o for _t, o, _k in got] == ["a", "c"], got
    # --opt memq=1: the memory pins from the pad's input flop, only in a pass with wioreg
    for wq, memq, want in ((True, 1, "io/A_Q"), (True, 0, "io/A_O"), (False, 1, "io/A_O")):
        fr.OPTS = {"memq": memq}
        g = SimpleNamespace(arr=SimpleNamespace(wq=wq, io_tiles=["io"], pads=lambda t: "AB", canon=lambda t, n: f"{t}/{n}"))
        assert fr.mem_src(SimpleNamespace(g=g), "io/A_O") == want, (wq, memq)
    fr.OPTS = {}
    print("test_wioreg: PASS")


if __name__ == "__main__":
    main()
