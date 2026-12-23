#!/usr/bin/env python3
"""Detection from random power-up states (fastsim.by_states), on a netlist of a few gates.

  python3 tests/sim/test_states.py

y = (!a & y) | (!a & !y) is !a as a function, but with a = 0 the gates hold the X that y starts
at: the three-valued run gives no value, every 0 / 1 start gives 1. A fault on a is then detected from
every state. m = q & en shows the flop q, never clocked, only when en is stuck at 1: that fault is
found from some power-up states and not from others, so it must not count. An output the model
leaves undefined (q) is not looked at.
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import common  # noqa: E402,F401  (puts src on the path)
from fabtest.sim.fastsim import fastsim  # noqa: E402

PORTS = {"a": 2, "en": 3, "ck": 4, "y": 5, "m": 6, "q": 7}
INNER = {"n8": 8, "n9": 9, "n10": 10, "na": 11}
CELLS = [("$_NOT_", {"A": 2, "Y": 11}), ("$_AND_", {"A": 11, "B": 5, "Y": 8}), ("$_NOT_", {"A": 5, "Y": 9}), ("$_AND_", {"A": 11, "B": 9, "Y": 10}),
         ("$_OR_", {"A": 8, "B": 10, "Y": 5}), ("$_AND_", {"A": 7, "B": 3, "Y": 6}),
         ("$_DFFE_PP_", {"C": 4, "E": 3, "D": 2, "Q": 7})]


def main() -> int:
    mod = {"attributes": {"top": "1"},
           "ports": {n: {"direction": "input" if b < 5 else "output", "bits": [b]} for n, b in PORTS.items()},
           "netnames": {n: {"hide_name": 0, "bits": [b], "attributes": {}} for n, b in [*PORTS.items(), *INNER.items()]},
           "cells": {f"g{i}": {"hide_name": 0, "type": t, "parameters": {}, "attributes": {},
                               "port_directions": {p: "output" if p in "YQ" else "input" for p in c},
                               "connections": {p: [b] for p, b in c.items()}} for i, (t, c) in enumerate(CELLS)}}
    with tempfile.TemporaryDirectory() as t:
        p = Path(t) / "n.json"
        p.write_text(json.dumps({"modules": {"top": mod}}))
        nl = fastsim.Netlist("states", p)
    rows = np.array([[0, 0, 0], [0, 0, 0], [1, 0, 0], [0, 0, 0]], dtype=np.uint8)   # a, en, ck
    st = fastsim.Stim("s", ["a", "en", "ck"], rows, np.array([0, 1, 1, 1], dtype=np.uint8), ["y", "m", "q"],
                      ["10x", "00x", "10x"])
    faults = [("a", 0), ("a", 1), ("en", 1), ("m", 1), ("q", 1)]
    items = [(nl.net_bit[n], v) for n, v in faults]
    bad = []
    free = fastsim.Stim("s", st.in_names, rows, st.sample, st.out_names, None)
    if "x" not in "".join(o[0] for o in fastsim.outputs(nl, free)):
        bad.append("the loop gives a value in the three-valued run: this netlist tests nothing")
    for n in (8, 16):
        got = dict(zip(faults, fastsim.by_states(nl, st, items, 1, n, 2)))
        want = {("a", 0): True, ("a", 1): True, ("en", 1): False, ("m", 1): True, ("q", 1): False}
        if got != want:
            bad.append(f"{n} states: {got}")
    one = [fastsim.Engine(nl, [st], 1, 200).run_one([items[2]], 0, state=(k, 1))[0] for k in range(1, 9)]
    if set(one) != {"D", "U"}:
        bad.append(f"en stuck at 1 from single states: {one}, expected both D and U")
    # a kernel that gives up on the fault-free lane next to more than one fault: same statuses, by halves
    real, want = fastsim.kernel, fastsim.Engine(nl, [free], 1, 200).run_one(items, 0)
    for most, ok in ((1, True), (-1, False)):
        fastsim.kernel = lambda *a, **k: -1 if len(a[7]) > most else real(*a, **k)
        try:
            got = fastsim.Engine(nl, [free], 1, 200).run_one(items, 0)
            if not ok or got != want:
                bad.append(f"halved batches: {got}, expected {want if ok else 'an error'}")
        except RuntimeError:
            if ok:
                bad.append("a batch whose fault-free lane does not settle is not halved")
        finally:
            fastsim.kernel = real
    st.expected = ["10x", "00x", "00x"]
    try:
        fastsim.by_states(nl, st, items, 1, 1, 1)
        bad.append("a fault-free value other than the model's did not stop")
    except RuntimeError:
        pass
    for b in bad:
        print("test_states:", b)
    print(f"test_states: {'FAIL' if bad else 'pass'}")
    return bool(bad)


if __name__ == "__main__":
    sys.exit(main())
