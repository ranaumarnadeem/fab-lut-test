#!/usr/bin/env python3
"""Power-up rules on small netlists (REVIEW 1.2, 1.3).

  written   the kernel's written masks: definitely (latch enable 1, flop clean edge with
            enable 1) and possibly (latch enable 1 or X, flop possible edge)
  coupling  three configs in the order c1, c0, c2 and one X-only fault. c1 sees the fault
            only when latch L is 0, c2 only when L is 1. When no config writes L, L holds its
            power-up value through the test: detected for either value. When c0 writes 0
            into L, a chip powering up with L = 1 escapes (c1 sees 1, c2 then sees 0): the
            check must not call it detected (the old one deposited the same value in every
            config and did).
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_kernel_oracle import DFF, TMP, Toy  # noqa: E402  (also puts src on sys.path)

from fabtest.sim.fastsim import fastsim, powerup as pu_mod  # noqa: E402


def stim(name, t, rows):
    rows = np.ascontiguousarray(np.array(rows, dtype=np.uint8))
    return fastsim.Stim(name, t.inputs, rows, np.ones(len(rows), dtype=np.uint8),
                        [f"o_{o}" for o in t.outputs], None)


def case_written() -> list[str]:
    t = Toy()
    we, d, clk, never = t.inp("we"), t.inp("d"), t.inp("clk"), t.inp("never")
    x = t.net("x")
    t.cell("$_DLATCH_P_", "l1", we, d)                                  # written
    t.cell("$_DLATCH_P_", "l2", t.cell("$_AND_", "wex", we, x), d)      # enable X: possibly
    t.cell("$_DLATCH_P_", "l3", never, d)                               # never
    t.cell(DFF, "f1", clk, "1", d)                                      # clean edge: written
    t.cell(DFF, "f2", t.cell("$_OR_", "cx", clk, x), "1", d)            # X clock: possibly
    t.outputs = ["l1", "l2", "l3", "f1", "f2"]
    rows = [(0, 1, 0, 0), (1, 1, 0, 0), (0, 1, 0, 0), (0, 1, 1, 0), (0, 1, 0, 0), (0, 0, 0, 0)]
    nl = fastsim.Netlist("written", t.write(TMP / "written.json"))
    st = stim("w", t, rows)
    n = len(nl.store)
    wr, pw, sh, sl = (np.zeros((n, 1), dtype=np.uint64) for _ in range(4))
    res = np.zeros(64, dtype=np.uint8)
    gold = np.zeros(len(rows) * len(t.outputs), dtype=np.uint8)
    rc = fastsim.kernel(fastsim.build_lib(), nl, 1, [nl.port_bits[i] for i in t.inputs], st.rows, st.sample,
                        [nl.port_bits[o] for o in st.out_names], [], [], res, gold, 200 * nl.n_cells,
                        store=(wr, pw, sh, sl))
    bad = [] if rc == 0 else [f"kernel returned {rc}"]
    want = {"c_l1": (1, 1), "c_l2": (0, 1), "c_l3": (0, 0), "c_f1": (1, 1), "c_f2": (0, 1)}
    for k, name in enumerate(nl.store_names):
        got = (int(wr[k, 0]) & 1, int(pw[k, 0]) & 1)
        if got != want[name]:
            bad.append(f"{name}: (definitely, possibly) written {got}, want {want[name]}")
    return bad


def coupling(write_in_c0: bool) -> str:
    t = Toy()
    we, dv, m, m2, n = (t.inp(i) for i in ("we", "dv", "m", "m2", "n"))
    L = t.cell("$_DLATCH_P_", "L", we, dv)
    # out = L | n where m = 1, out2 = ~L | n where m2 = 1, else 0; the fault: n stuck at 0
    t.outputs = [t.cell("$_OR_", "out", t.cell("$_AND_", "a1", L, m), t.cell("$_AND_", "b1", n, m)),
                 t.cell("$_OR_", "out2", t.cell("$_AND_", "a2", t.cell("$_NOT_", "nL", L), m2),
                        t.cell("$_AND_", "b2", n, m2))]
    path = t.write(TMP / f"coupling{int(write_in_c0)}.json")
    nl = fastsim.Netlist(f"coupling{int(write_in_c0)}", path)
    # inputs: we, dv, m, m2, n. c0 observes nothing and writes L = 0 when asked
    c0 = [(0, 0, 0, 0, 1), (int(write_in_c0), 0, 0, 0, 1), (0, 0, 0, 0, 1)]
    c1 = [(0, 0, 0, 0, 1), (0, 0, 1, 0, 1)]
    c2 = [(0, 0, 0, 0, 1), (0, 0, 0, 1, 1)]
    stims = [stim("c1", t, c1), stim("c0", t, c0), stim("c2", t, c2)]
    names, stat = fastsim.run_faults("coupling", stims, [{"net": "n", "polarity": 0}], jobs=1, W=1,
                                     do_collapse=False, nl=nl, quiet=True, limit_factor=200)
    s = stat[0]
    if s != {"c0": "U", "c1": "P", "c2": "P"}:
        return f"fault simulation {s}, the case needs c0 U, c1 P, c2 P"
    pu = pu_mod.PowerUp(nl, stims, path, limit_factor=200)
    v = pu.decide([{"net": "n", "polarity": 0, "id": "0"}], {0: ["c1", "c2"]}, verbose=False, jobs=1)
    return v[0]["verdict"]


def case_coupling() -> list[str]:
    bad = []
    a, b = coupling(False), coupling(True)
    if a != "detected":
        bad.append(f"L never written: verdict {a}, want detected")
    if b != "not proven":
        bad.append(f"L written by c0: verdict {b}, want not proven")
    return bad


CASES = {"written": case_written, "coupling": case_coupling}


def main() -> None:
    names = [a for a in sys.argv[1:] if not a.startswith("-")] or list(CASES)
    fails = []
    for n in names:
        bad = CASES[n]()
        print(f"{'ok  ' if not bad else 'FAIL'} {n}" + ("".join(f"\n  {b}" for b in bad)), flush=True)
        if bad:
            fails.append(n)
    print(f"power-up rules: {len(names) - len(fails)} of {len(names)} cases pass")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
