#!/usr/bin/env python3
"""Direct flop-to-flop paths in a gate-level netlist (fabtest synth/netlist.json).

usage: python3 scripts/ffrace.py <work dir or netlist.json> [--all]

The zero-delay fault simulator (sim/fastsim) ranks every $_DFFE_PP_ 0 and evaluates the flops
of one clock edge one after the other: a flop whose D is another flop's Q on the same clock
(through BUFs only, no other gate) may sample the new value of that flop instead of the old
one, depending on the evaluation order (a shift by one clock, bit by bit). The model has no
such race, so the config fails the fault-free check, or worse, a test is graded on a wrong
gold value. Found in the BlockRAM bypass what-if (bypass_q -> rd_dout_additional_register,
bits 16..31 where the read width mux is a wire); the F1 netlist has none. Exit 1 when such
a pair exists, 0 when none. --all: list every pair (default: the first 10).
"""
import sys
from pathlib import Path


def pairs(nl) -> list[tuple[str, str]]:
    from fabtest.sim.fastsim import fastsim
    dff = fastsim.TYPES["$_DFFE_PP_"]
    buf = fastsim.TYPES.get("$_BUF_", -1)
    drv = {int(o): i for i, o in enumerate(nl.out)}
    name = {b: n for n, b in nl.net_bit.items()}
    out = []
    for i in range(nl.n_cells):
        if nl.type[i] != dff:
            continue
        j = drv.get(int(nl.c[i]))
        while j is not None and nl.type[j] == buf:
            j = drv.get(int(nl.a[j]))
        if j is not None and nl.type[j] == dff and int(nl.a[j]) == int(nl.a[i]):
            out.append((name.get(int(nl.out[j]), str(int(nl.out[j]))), name.get(int(nl.out[i]), str(int(nl.out[i])))))
    return out


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if len(args) != 1:
        print(__doc__)
        return 2
    p = Path(args[0])
    if p.is_dir():
        p = p / "synth" / "netlist.json"
    from fabtest.sim.fastsim import fastsim
    nl = fastsim.Netlist("fabtest", p)
    ps = pairs(nl)
    print(f"ffrace: {p}: {len(ps)} direct flop-to-flop pairs on the same clock")
    for a, b in ps if "--all" in sys.argv else ps[:10]:
        print(f"  {a} -> {b}")
    return 1 if ps else 0


if __name__ == "__main__":
    sys.exit(main())
