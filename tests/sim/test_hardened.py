#!/usr/bin/env python3
"""The hardened tile import (synth/hardened.py) on a small cell library, no PDK needed.

  python3 tests/sim/test_hardened.py

  - every cell's gates have the liberty function, and are exact in three-valued logic (X only
    where the unknown inputs can change the output);
  - every net of the hardened netlist keeps its name, a buffer keeps both of its nets, and the
    nets inside a cell are cellint__<k>;
  - cells without pins (fill, taps) are left out, whether the library has them or not;
  - too few latches for the configuration bits, a missing tile or an unknown cell stop.
"""
from __future__ import annotations

import itertools
import json
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from common import TEST_RUNS  # noqa: E402  (puts src on the path)
from fabtest import synth  # noqa: E402
from fabtest.synth import hardened  # noqa: E402


def cell(name: str, fn: dict, extra: str = "", ins: str = "") -> str:
    pins = "".join(f'pin({p}) {{ direction : input; }}\n' for p in ins.split())
    return f"cell({name}) {{ {extra}\n{pins}" + "".join(
        f'pin({p}) {{ direction : output; function : "{f}"; }}\n' for p, f in fn.items()) + "}\n"


LIB = "library(mini) {\n" + "".join([
    cell("INV", {"Y": "!A"}, ins="A"), cell("BUF", {"X": "A"}, ins="A"), cell("ND2", {"Y": "!(A&B)"}, ins="A B"),
    cell("MUX2", {"X": "(A&!S)|(B&S)"}, ins="A B S"), cell("XOR2", {"X": "A^B"}, ins="A B"),
    cell("AOI", {"Y": "!((A&B)|C)"}, ins="A B C"),
    cell("MUX4", {"X": "(A&!S&!T)|(B&S&!T)|(C&!S&T)|(D&S&T)"}, ins="A B C D S T"),
    cell("LAT", {"Q": "IQ"}, 'latch(IQ,IQN) { enable : "G"; data_in : "D"; }', "D G"),
    cell("DFF", {"Q": "IQ"}, 'ff(IQ,IQN) { clocked_on : "CK"; next_state : "D"; }', "D CK")]) + "}\n"

NL = """module T (input [1:0] D, input G, input CK, input A, output [1:0] Z, output Q);
  wire _01_; wire _02_; wire \\cfg[0] ; wire \\cfg[1] ; wire \\hold.net ;
  FILL fill_1 ();
  FILL \\fill.2  ();
  LAT l0 (.D(D[0]), .G(G), .Q(\\cfg[0] ));
  LAT l1 (.D(D[1]), .G(G), .Q(\\cfg[1] ));
  BUF b0 (.A(A), .X(\\hold.net ));
  INV i0 (.A(\\hold.net ), .Y(_01_));
  MUX2 m0 (.A(_01_), .B(\\hold.net ), .S(\\cfg[0] ), .X(_02_));
  AOI a0 (.A(_02_), .B(\\cfg[1] ), .C(_01_), .Y(Z[0]));
  XOR2 x0 (.A(_02_), .B(_01_), .X(Z[1]));
  DFF f0 (.D(_02_), .CK(CK), .Q(Q));
endmodule
"""


def ternary(m: dict, vals: dict, out: int) -> tuple[int, int]:
    """(can be 1, can be 0) of net out, gate by gate."""
    v = {"0": (0, 1), "1": (1, 0), **vals}
    drv = {c["connections"]["Y"][0]: c for c in m["cells"].values()}

    def ev(b):
        if b not in v:
            c = drv[b]
            a = ev(c["connections"]["A"][0])
            if c["type"] == "$_NOT_":
                a = a[::-1]
            elif c["type"] != "$_BUF_":
                q = ev(c["connections"]["B"][0])
                a = (a[0] & q[0], a[1] | q[1]) if c["type"] == "$_AND_" else (a[0] | q[0], a[1] & q[1])
            v[b] = a
        return v[b]
    return ev(out)


FN = {"INV": lambda a: not a, "BUF": lambda a: a, "ND2": lambda a, b: not (a and b), "XOR2": lambda a, b: a != b,
      "MUX2": lambda a, b, s: b if s else a, "AOI": lambda a, b, c: not (a and b or c),
      "MUX4": lambda a, b, c, d, s, t: (d if s else c) if t else (b if s else a)}


def stops(why: str, f, *a) -> bool:
    try:
        f(*a)
    except SystemExit as e:
        return why in str(e)
    return False


def main() -> int:
    bad = []
    TEST_RUNS.mkdir(parents=True, exist_ok=True)   # not /tmp: YoWASP yosys has its own
    with tempfile.TemporaryDirectory(dir=TEST_RUNS) as t:
        w = Path(t)
        lib, src = w / "mini.lib", w / "nl"
        src.mkdir()
        lib.write_text(LIB)
        (src / "T.nl.v").write_text(NL)
        if not stops("for: U", hardened.store, w, src, lib, ["T", "U"], synth.yosys()):
            bad.append("a tile without a netlist did not stop")
        (src / "T.nl.v").write_text(NL.replace("AOI a0", "NOCELL a0"))
        if not stops("NOCELL", hardened.store, w, src, lib, ["T"], synth.yosys()):
            bad.append("an unknown cell did not stop")
        (src / "T.nl.v").write_text(NL)
        # the whole library, cell by cell
        subprocess.run([synth.yosys(), "-q", "-p", f'read_liberty "{lib}"; write_json "{w / "lib.json"}"'], check=True)
        d = hardened.cell_gates(json.loads((w / "lib.json").read_text()))
        for name, fn in FN.items():
            m = d["modules"][name]
            ins = [m["ports"][p]["bits"][0] for p in sorted(p for p in m["ports"] if m["ports"][p]["direction"] == "input")]
            out = next(p["bits"][0] for p in m["ports"].values() if p["direction"] == "output")
            for vals in itertools.product(((0, 1), (1, 0), (1, 1)), repeat=len(ins)):
                res = {bool(fn(*x)) for x in itertools.product(*[[b for b in (1, 0) if v[1 - b]] for v in vals])}
                if ternary(m, dict(zip(ins, vals)), out) != (int(True in res), int(False in res)):
                    bad.append(f"{name}: wrong or inexact at {vals}")
                    break
        # one tile
        hardened.store(w, src, lib, ["T"], synth.yosys())

        def tile(bits):
            out = w / "T"
            (w / "T.ys").write_text(hardened.script("T", w, synth.SYNTH / "xor_decompose.v", out))
            subprocess.run([synth.yosys(), "-q", "-s", str(w / "T.ys")], check=True)
            hardened.tidy(w / "T.json", "T", bits)
        tile(2)
        m = json.loads((w / "T.json").read_text())["modules"]["T"]
        real = {n for n in m["netnames"] if not hardened.CELLINT.search(n)}
        want = {"D", "G", "CK", "A", "Z", "Q", "_01_", "_02_", "cfg[0]", "cfg[1]", "hold.net"}
        if real != want:
            bad.append(f"net names {sorted(real ^ want)} differ")
        bits = [b for v in m["netnames"].values() for b in v["bits"]]
        if len(bits) != len(set(bits)):
            bad.append("a net has two names")
        if not stops("fewer than", tile, 3):
            bad.append("a missing configuration latch did not stop")
    for b in bad:
        print("test_hardened:", b)
    print(f"test_hardened: {'FAIL' if bad else 'pass'} ({len(FN)} cells, 1 tile)")
    return bool(bad)


if __name__ == "__main__":
    sys.exit(main())
