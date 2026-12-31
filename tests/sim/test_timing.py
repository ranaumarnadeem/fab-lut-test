#!/usr/bin/env python3
"""fabtest timing (timing.py) on a tile small enough to add its delays up by hand.

  python3 tests/sim/test_timing.py

  - without any tool: the latches of a tile by frame and bit, through buffers; a missing latch, a bad
    --corner and wrong loop counts stop; a ring of buffers is told from a loop with logic in it; the ways
    through a gate that constants close, and the Liberty cell without them; T of pulses T / 2 long; the report;
  - with OpenSTA (sta on the PATH or FABTEST_STA), else left out: the time of the short and of the long
    route of a tile, chosen by a configuration latch, a LUT output made constant, the ring reported. The long
    route is part of a loop of the netlist that the config opens (OpenSTA 3 would cut it); closed, it is reported.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from common import TEST_RUNS  # noqa: E402  (puts src on the path)
from fabtest import timing  # noqa: E402

BUF = {"ports": {"A": ("input", 2), "X": ("output", 3)}, "cells": [("$_BUF_", {"A": 2, "Y": 3})]}
INV = {"ports": {"A": ("input", 2), "Y": ("output", 3)}, "cells": [("$_NOT_", {"A": 2, "Y": 3})]}
LAT = {"ports": {"D": ("input", 2), "G": ("input", 3), "Q": ("output", 4)},   # yosys: a second latch for the inverted output
       "cells": [("$_NOT_", {"A": 5, "Y": 6}), ("$_DLATCH_P_", {"D": 2, "E": 3, "Q": 4}), ("$_DLATCH_P_", {"D": 2, "E": 3, "Q": 5})]}
MUX = {"ports": {"A": ("input", 2), "B": ("input", 3), "S": ("input", 4), "X": ("output", 5)},
       "cells": [("$_OR_", {"A": 7, "B": 8, "Y": 5}), ("$_NOT_", {"A": 4, "Y": 6}), ("$_AND_", {"A": 2, "B": 6, "Y": 7}), ("$_AND_", {"A": 3, "B": 4, "Y": 8})]}
DFF = {"ports": {"D": ("input", 2), "CK": ("input", 3), "Q": ("output", 4)}, "cells": [("$_DFFE_PP_", {"D": 2, "C": 3, "E": "1", "Q": 4})]}

# f0 -> mux m0 input A directly, input B through m1 i1 i2; cfg 0 (frame 1, bit 2, its data through a buffer) chooses -> f1;
# cfg 1: m1 takes m0's output instead of f0, a loop when cfg 0 is 1 too; r0 r1 r2: a ring of buffers
CELLS = {"l0": ("LAT", {"D": "d2", "G": "FrameStrobe[1]", "Q": "c0"}), "b0": ("BUF", {"A": "FrameData[2]", "X": "d2"}),
         "l1": ("LAT", {"D": "FrameData[0]", "G": "FrameStrobe[0]", "Q": "c1"}),
         "f0": ("DFF", {"D": "FrameData[3]", "CK": "UserCLK", "Q": "q0"}),
         "m1": ("MUX", {"A": "q0", "B": "n3", "S": "c1", "X": "n0"}),
         "i1": ("INV", {"A": "n0", "Y": "n1"}), "i2": ("INV", {"A": "n1", "Y": "n2"}),
         "m0": ("MUX", {"A": "q0", "B": "n2", "S": "c0", "X": "n3"}), "f1": ("DFF", {"D": "n3", "CK": "UserCLK", "Q": "Z"}),
         "r0": ("BUF", {"A": "k2", "X": "k0"}), "r1": ("BUF", {"A": "k0", "X": "k1"}), "r2": ("BUF", {"A": "k1", "X": "k2"}),
         "spare": ("BUF", {"A": "k1"})}
PORTS = {"FrameData": ("input", 4), "FrameStrobe": ("input", 2), "UserCLK": ("input", 1), "Z": ("output", 1)}


def tile_json() -> dict:
    ids: dict = {}

    def nid(n):
        return ids.setdefault(n, len(ids) + 2)
    lib = {n: {"ports": {p: {"direction": d, "bits": [b]} for p, (d, b) in m["ports"].items()},
               "cells": {f"c{k}": {"type": t, "connections": {p: [b] for p, b in c.items()}} for k, (t, c) in enumerate(m["cells"])}}
           for n, m in (("BUF", BUF), ("INV", INV), ("LAT", LAT), ("MUX", MUX), ("DFF", DFF))}
    ports = {n: {"direction": d, "bits": [nid(f"{n}[{k}]" if w > 1 else n) for k in range(w)]} for n, (d, w) in PORTS.items()}
    cells = {i: {"type": t, "connections": {p: [nid(n)] for p, n in c.items()}} for i, (t, c) in CELLS.items()}
    cells["spare"]["connections"]["X"] = []   # as yosys writes an open output
    return {"modules": {**lib, "T": {"ports": ports, "cells": cells, "netnames": {n: {"bits": [b]} for n, b in ids.items()}}}}


def verilog() -> str:
    nets = sorted({n for _, c in CELLS.values() for n in c.values() if "[" not in n} - set(PORTS))
    return ("module T (" + ", ".join(PORTS) + ");\n" + "".join(f"  {d} {f'[{w - 1}:0] ' if w > 1 else ''}{n};\n" for n, (d, w) in PORTS.items())
            + "".join(f"  wire {n};\n" for n in nets)
            + "".join(f"  {t} {i} (" + ", ".join(f".{p}({n})" for p, n in c.items()) + ");\n" for i, (t, c) in CELLS.items()) + "endmodule\n")


def arc(rel: str, delay: float, typ: str = "") -> str:
    v = "".join(f'{k}(scalar) {{ values("{x}"); }} ' for k, x in (("cell_rise", delay), ("cell_fall", delay), ("rise_transition", 0), ("fall_transition", 0)))
    return f'timing() {{ related_pin : "{rel}"; {f"timing_type : {typ}; " if typ else ""}{v}}}\n'


def liberty() -> str:
    """Delays in ns: buffer 0.1, inverter 0.25, mux 0.5, flop 0.3 with a setup time of 0.05."""
    def cell(n, ins, out, fn, arcs, extra=""):
        return (f"cell({n}) {{ {extra}\n" + "".join(f"pin({p}) {{ direction : input; capacitance : 0; {x} }}\n" for p, x in ins.items())
                + f'pin({out}) {{ direction : output; function : "{fn}"; {arcs} }}\n}}\n')
    con = "".join(f'timing() {{ related_pin : "CK"; timing_type : {t}; rise_constraint(scalar) {{ values("{v}"); }} '
                  f'fall_constraint(scalar) {{ values("{v}"); }} }}\n' for t, v in (("setup_rising", 0.05), ("hold_rising", 0)))
    return ('library(mini) { delay_model : table_lookup; time_unit : "1ns"; capacitive_load_unit(1, pf); voltage_unit : "1V"; current_unit : "1mA"; '
            'pulling_resistance_unit : "1kohm"; leakage_power_unit : "1nW"; nom_voltage : 1; nom_temperature : 25; nom_process : 1;\n'
            + "".join(f"{a}_threshold_pct_{e} : {v}; " for a, v in (("input", 50), ("output", 50), ("slew_lower", 20), ("slew_upper", 80))
                      for e in ("rise", "fall")) + "\n"
            + cell("BUF", {"A": ""}, "X", "A", arc("A", 0.1)) + cell("INV", {"A": ""}, "Y", "!A", arc("A", 0.25))
            + cell("MUX", {"A": "", "B": "", "S": ""}, "X", "(A&!S)|(B&S)", arc("A", 0.5) + arc("B", 0.5) + arc("S", 0.5))
            + cell("DFF", {"D": con, "CK": "clock : true;"}, "Q", "IQ", arc("CK", 0.3, "rising_edge"),
                   'ff(IQ, IQN) { clocked_on : "CK"; next_state : "D"; }')
            + cell("LAT", {"D": "", "G": "clock : true;"}, "Q", "IQ", arc("G", 0.1, "rising_edge") + arc("D", 0.1),
                   'latch(IQ, IQN) { enable : "G"; data_in : "D"; }') + "}\n")


def stops(why: str, f, *a) -> bool:
    try:
        f(*a)
    except SystemExit as e:
        return why in str(e)
    return False


LOG = """LOOPS FF00
Warning: There are 2 combinational loops in the design.
  T1/r0/X
  T1/r1/A
  T1/r1/X
  | loop cut point
  T1/r0/A
  --------------------------------
  T1/m0/A
  T1/m0/X
  T1/r1/X
  --------------------------------
END FF00
LOOPS FF01
END FF01
"""


def main() -> int:
    bad = []

    def check(ok, what):
        if not ok:
            bad.append(what)
    t = timing.Tile("T", tile_json(), 2)
    check(sorted(t.latches) == [("l0/Q", 1, 2), ("l1/Q", 0, 0)], f"latches {t.latches}")
    check(t.bufs == {"b0", "r0", "r1", "r2", "spare"}, f"buffers {t.bufs}")
    check(t.driver("n3") == "m0/X" and t.driver("nothing") is None, "the pin that drives a net")
    check(stops("for 3 configuration bits", timing.Tile, "T", tile_json(), 3), "a missing configuration latch did not stop")
    d = tile_json()
    d["modules"]["T"]["cells"]["l1"]["connections"] = dict(d["modules"]["T"]["cells"]["l0"]["connections"], Q=[999])
    check(stops("1 different bits", timing.Tile, "T", d, 2), "two latches of one bit did not stop")
    # inputs A B S: X = S ? B : A
    check(timing._gate(tile_json()["modules"]["MUX"]) == (["A", "B", "S"], {"X": 0b11001010}), "the truth table of a mux")
    check(timing._gate(tile_json()["modules"]["DFF"]) is None, "a flop taken for a gate")
    check(timing._left(0b11001010, 3, ((2, 1),)) == (None, {0, 2}) and timing._left(0b11001010, 3, ((0, 1), (1, 1))) == (1, {0, 1, 2}),
          "what is left of a mux with constants")
    way = lambda *ins: frozenset(("X", p) for p in ins)   # noqa: E731
    check(t.unused(set(), {}) == {"m0": way("B", "S"), "m1": way("B", "S")}, f"unused, both muxes on A: {t.unused(set(), {})}")
    check(t.unused({"l0/Q"}, {}) == {"m0": way("A", "S"), "m1": way("B", "S")}, "unused, m0 on B")
    check(t.unused(set(), {"m1/X": 1}) == {"m0": way("B", "S"), "m1": way("A", "B", "S"), "i1": frozenset({("Y", "A")}), "i2": frozenset({("Y", "A")})},
          "unused behind a constant output")
    lp = timing.loops(LOG)
    check([len(x) for x in lp["FF00"]] == [4, 3] and lp["FF01"] == [], f"loops read {lp}")
    check(timing.rings(lp["FF00"], {"T1/r0", "T1/r1"}) == ["T1/m0/A"], "a loop with logic in it taken for a ring of buffers")
    check(stops("reports 3 loops", timing.loops, LOG.replace("are 2", "are 3")), "a loop that is not listed did not stop")
    check(stops("--corner", timing.corner, "ss") and stops("no file", timing.corner, "ss=max:/nowhere.lib"), "a bad --corner did not stop")
    check(timing.period({"rise": 5.0, "fall": 3.0}) == 6.0 and timing.period({"rise": 7.0, "fall": 3.0}) == 7.0, "T of pulses T / 2 long")
    mac = {"macro_clock_ns": {"tt": [1.0, 1.5, 1.25]}}
    row = {"rise": 5.0, "fall": 3.0, "hold": -0.5, "hold_path": ["a/Q", "b/D"], "T": 6.0}
    text = timing.report({**mac, "corners": [{"name": "tt"}], "margin_pct": 10, "configs": {"FF00": {"tt": row}}, "T_ns": {"FF00": 6.6}}, "mini")
    check("In 1 configs" in text and "0.50 ns too early (tt, FF00: a/Q to b/D)" in text and "6.6" in text and "1.00 to 1.50, timed with 1.25" in text, f"report:\n{text}")

    exe = os.environ.get("FABTEST_STA") or shutil.which("sta")
    if exe:
        TEST_RUNS.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=TEST_RUNS) as tmp:
            w = Path(tmp)
            (w / "hardened").mkdir()
            (w / "hardened" / "T.v").write_text(verilog())
            (w / "mini.lib").write_text(liberty())
            (w / "macros.v").write_text("")
            (w / "top.v").write_text("module eFPGA (UserCLK, FrameData, FrameStrobe, Z);\n  input UserCLK; input [3:0] FrameData; input [1:0] FrameStrobe; "
                                     "output Z;\n  T Tile_X0Y0_T (.FrameData(FrameData), .FrameStrobe(FrameStrobe), .UserCLK(UserCLK), .Z(Z));\nendmodule\n")
            (w / "T.nom.spef").write_text('*SPEF "IEEE 1481-1998"\n*DESIGN "T"\n*DATE ""\n*VENDOR ""\n*PROGRAM ""\n*VERSION ""\n*DESIGN_FLOW ""\n*DIVIDER /\n'
                                          "*DELIMITER :\n*BUS_DELIMITER []\n*T_UNIT 1 NS\n*C_UNIT 1 PF\n*R_UNIT 1 OHM\n*L_UNIT 1 HENRY\n*D_NET q0 0\n*CONN\n*I f0:Q O\n*I m0:A I\n*END\n")
            spec = SimpleNamespace(grid=[["T"]])
            cn = {"name": "tt", "rc": "nom", "libs": [str(w / "mini.lib")]}
            at = "Tile_X0Y0_T/"
            none = {0: [], 1: []}
            cfgs = [("FF00", [], none, []), ("FF01", [at + "l0/Q"], none, []), ("FF02", [], {0: [], 1: [at + "m0/X"]}, []),
                    ("FF03", [at + "l1/Q"], none, []), ("FF04", [at + "l0/Q", at + "l1/Q"], none, [])]
            dsg, got, lp, log, lib = {"top": "eFPGA", "at": ""}, {}, {}, "", timing.Library(cn["libs"])
            for cfg in cfgs:
                text, cells = timing.netlist(spec, w, w, dsg, {"T": t}, cfg)
                (w / "c.v").write_text(text)
                (w / "c.lib").write_text(lib.without(cells))
                (w / "t.tcl").write_text(timing.script(spec, w, cn, w, dsg, {"T": t}, cfg, w / "c.v", w / "c.lib", w / "t.res"))
                (w / "t.res").unlink(missing_ok=True)
                r = subprocess.run([exe, "-no_splash", "-exit", str(w / "t.tcl")], capture_output=True, text=True)
                log = r.stdout + r.stderr
                got.update({tuple(x.split()[:2]): x.split()[2] for x in ((w / "t.res").read_text().splitlines() if (w / "t.res").exists() else [])})
                lp.update(timing.loops(log))
            # clock to Q 0.3, mux 0.5, setup 0.05; the long route has a mux and two inverters more
            want = {("FF00", "rise"): 0.85, ("FF01", "rise"): 1.85, ("FF02", "rise"): None, ("FF03", "rise"): 0.85, ("FF01", "fall"): None,
                    ("FF00", "hold"): 0.8, ("FF01", "hold"): 1.8}   # hold: the slack, positive when the path is slow enough
            diff = {k: (got.get(k), v) for k, v in want.items() if not (got.get(k) == "none" if v is None else k in got and got[k] != "none"
                                                                        and abs(float(got[k]) - v) < 0.001)}   # 1 ps: single precision
            check(not diff, f"OpenSTA: got, want {diff}\n{log[-1500:] if not got else ''}")
            if got:
                logic = {f: timing.rings(lp.get(f, []), {at + b for b in t.bufs}) for f, *_ in cfgs}
                check(all(len(lp.get(f, [])) == 1 + (f == "FF04") and len(logic[f]) == (f == "FF04") for f in logic), f"the ring and the loop of FF04: {lp}")
    for b in bad:
        print("test_timing:", b)
    print(f"test_timing: {'FAIL' if bad else 'pass'} (" + (f"OpenSTA {timing.version(exe)} on a tile of {len(CELLS)} cells" if exe else "no OpenSTA: without its part") + ")")
    return bool(bad)


if __name__ == "__main__":
    sys.exit(main())
