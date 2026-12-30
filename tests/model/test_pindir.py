#!/usr/bin/env python3
"""route --opt pindir: configs that test through shared pins. No local data needed:
  - the model (fabric.Array.ops through stand-ins): the pin is the pad's own output while it drives
    and the tester's value while T releases it; only the driving pads are observed; the grade
    keeps the pin apart from what the fabric reads;
  - the vectors: the reset pad high up to the pulse, the driving pads at 0 once they drive,
    also at a second pulse;
  - nothing is compared while the tester drives the driving pads itself;
  - the netlist with pins (sim/pins.py), simulated: the same rule in gates, also with an unknown T,
    and a loop through a pad; a set with both kinds of configs is refused;
  - which pads drive: never the reset pad, about half, every other pad in turn."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import numpy as np  # noqa: E402

from fabtest.model import fabric  # noqa: E402
from fabtest.patterns.config import fab_router as fr  # noqa: E402
from fabtest.patterns.config import pindir  # noqa: E402
from fabtest.sim import pins, stimuli  # noqa: E402
from fabtest.sim.fastsim import fastsim  # noqa: E402

T0 = (-1, 1)


def stand_in():
    """One W_IO tile: pad A drives (its output is NOT pad B), T from pad B."""
    ops = [("n1", "n", "PB"), ("A_O", "s", ["n1", "PA", "PB"]), ("B_O", "b", "PB"), ("top", "b", "n1")]
    return SimpleNamespace(io_tiles=[T0], lut_tiles=[], border_in=["PA", "PB"], border_out=["top"], NS=4, FULL=15,
                           ops=lambda sels, luts=None: list(ops), canon=lambda t, n: n, vecs=[3, 1, 2, 3], W=1,
                           out_or_pad=lambda t, p: f"P{p[0]}", n_rand=0)


def check_model() -> None:
    arr = stand_in()
    sels = {T0: {"__pin": "oi"}}
    assert fabric.pin_dirs(arr, {T0: {}}) is None and fabric.observed(arr, {T0: {}}) == ["top"]
    assert fabric.pin_dirs(arr, sels) == {(T0, "A"): "o", (T0, "B"): "i"}
    assert fabric.observed(arr, sels) == ["A_O"]
    # T = PB: 1 the tester's PA, 0 the pad's own output, NOT PB = 1
    flags, exp = fabric.seq_expected(arr, sels, None, [0b10, 0b11, 0b00, 0b01], {}, partial=True)
    assert flags == [1] * 4 and exp == ["0", "1", "1", "1"], exp
    ops, outs = fabric.grade_ops(arr, sels)
    d = {n: (op, a) for n, op, a in ops}
    assert outs == ["A_O|pin"] and d["A_O"] == ("b", "PA") and d["A_O|pin"][0] == "s", ops
    assert fabric.grade_ops(arr, {T0: {}}) == (arr.ops({}), ["top"])


def check_vectors() -> None:
    nb = 4
    ff = SimpleNamespace(io_tiles=[(-1, 1), (-1, 2)], border_in=[f"PAD/{y}{p}" for y in (1, 2) for p in "AB"],
                         vecs=[0b1111, 0b0101, 0b1111, 0b1010, 0b1111, 0b0110], W=1,
                         out_or_pad=lambda t, p: f"{t[1]}{p[0]}")
    base = {(-1, 1): {"__rst": "A_O_top", "__rst_at": 2}, (-1, 2): {}}
    plain = stimuli.config_vectors(ff, None, None, base)
    assert [v & 1 for v in plain] == [0, 0, 1, 0, 0, 0]
    pin = {t: {**s, "__pin": m} for (t, s), m in zip(base.items(), ("io", "oi"))}   # 1B and 2A drive
    got = stimuli.config_vectors(ff, None, None, pin)
    assert [v & 1 for v in got] == [1, 1, 1, 0, 0, 0], got
    assert [v & 0b0110 for v in got[3:]] == [0, 0, 0], got   # the tester lets them go
    assert [v >> 1 for v in got[:3]] == [v >> 1 for v in ff.vecs[:3]], got   # inputs before that
    assert [v >> 3 for v in got] == [v >> 3 for v in ff.vecs], (got, nb)
    # a second pulse: the tester does not drive them again; pulses in a row are one
    for at, fall in (([2, 4], 3), ([2, 3], 4)):
        pin[-1, 1]["__rst_at"] = at
        got = stimuli.config_vectors(ff, None, None, pin)
        assert [v & 1 for v in got] == [int(k <= 2 or k in at) for k in range(6)], (at, got)
        assert [v & 0b0110 for v in got] == [v & 0b0110 if k < fall else 0 for k, v in enumerate(ff.vecs)], (at, got)


def check_tester() -> None:
    """While the reset pad is high the tester drives the driving pads: nothing is compared then, and a pad
    that does not follow the tester is reported."""
    T1 = (-1, 2)
    ff = SimpleNamespace(border_in=["PAD/1A", "PAD/1B", "PAD/2A", "PAD/2B"], out_or_pad=lambda t, p: f"{t[1]}{p[0]}")
    dirs, i, j = {(T0, "A"): "i", (T0, "B"): "o", (T1, "A"): "o", (T1, "B"): "i"}, 1, 2
    vecs = [1 | 1 << i, 1 | 1 << j, 0, 0, 1]   # the reset pad (bit 0) is high in 0, 1 and 4
    sample = [0, 0] + [0, 0, 1] * 3 + [0, 0, 0] + [0, 0, 1]   # two load rows; nothing known in vector 3
    got = fabric.tester_drives(ff, dirs, (T0, "A"), vecs, sample, ["10", "01", "1x", "00"], 2)
    assert got == ([0] * 8 + [0, 0, 1] + [0] * 6, ["1x"], []), got
    # vector 1: the second pad drives a 0 against the tester's 1; vector 4: the first pad is unknown
    got = fabric.tester_drives(ff, dirs, (T0, "A"), vecs, sample, ["10", "00", "1x", "x0"], 2)
    assert got[1:] == (["1x"], [1, 4]), got


def check_netlist() -> None:
    """Two pads: A drives NOT (its own input) or a constant path, T from an input."""
    def cell(typ, **c):
        return {"type": typ, "connections": {k: [v] for k, v in c.items()}, "parameters": {}, "attributes": {},
                "port_directions": {k: "output" if k == "Y" else "input" for k in c}}

    def port(d, b):
        return {"direction": d, "bits": [b]}
    # nets: 2 O_top of A, 3 I_top of A, 4 T_top of A, 5 d, 6 t, 7 seen by the fabric
    m = {"attributes": {"top": "1"},
         "ports": {"A_O_top": port("input", 2), "A_I_top": port("output", 3), "A_T_top": port("output", 4),
                   "D": port("input", 5), "T": port("input", 6), "SEE": port("output", 7)},
         "cells": {"i": cell("$_BUF_", A=5, Y=3), "t": cell("$_BUF_", A=6, Y=4), "s": cell("$_NOT_", A=2, Y=7)},
         "netnames": {n: {"hide_name": 0, "bits": [b], "attributes": {}} for n, b in
                      (("A_O_top", 2), ("core.A_O", 2), ("A_I_top", 3), ("A_T_top", 4), ("D", 5), ("T", 6), ("SEE", 7))}}
    import json
    import tempfile
    d = pins.with_pins({"modules": {"fab": m}}, "k")
    assert "A_O_top" not in d["modules"]["fab"]["ports"] and d["creator"] == "k"
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "n.json"
        p.write_text(json.dumps(d))
        nl = fastsim.Netlist("fab", p)
        rows = [(e, dd, t) for e in (0, 1) for dd in (0, 1) for t in (0, 1)]
        st = fastsim.Stim("C", ["A_EXT", "D", "T"], np.array(rows, dtype=np.uint8), np.ones(8, dtype=np.uint8),
                          ["A_PIN", "SEE"], ["".join(map(str, (v, 1 - v))) for v in (dd if t else e for e, dd, t in rows)])
        assert fastsim.fault_free(nl, [st], 1) == {"C": None}
    for sets, want in (([{}, {}], False), ([{"a": {"__pin": "oi"}}] * 2, True)):
        assert pins.used_by({"configs": sets}) is want
    try:
        pins.used_by({"configs": [{}, {"a": {"__pin": "oi"}}]})
    except SystemExit as e:
        assert "separate runs" in str(e)
    else:
        raise AssertionError("a mixed set was not refused")


def check_released_loop() -> None:
    """The fabric feeds a released pad's input back, inverted, to the pad's output: no loop, the pin is the
    tester's. A gate that let I_top through while the pad is released kept the simulator on that ring."""
    import json
    import tempfile

    def cell(typ, **c):
        return {"type": typ, "connections": {k: [v] for k, v in c.items()}, "parameters": {}, "attributes": {},
                "port_directions": {k: "output" if k == "Y" else "input" for k in c}}
    n = 40   # nets: 2 O_top, 3 T_top, 4.. the way back, its last one I_top
    names = {"A_O_top": 2, "A_T_top": 3, "T": 4 + n, "A_I_top": 3 + n}
    ports = {k: {"direction": "input" if k in ("A_O_top", "T") else "output", "bits": [b]} for k, b in names.items()}
    cells = {f"c{k}": cell("$_NOT_" if k == 0 else "$_BUF_", A=2 if k == 0 else 3 + k, Y=4 + k) for k in range(n)}
    m = {"attributes": {"top": "1"}, "ports": ports, "cells": {**cells, "t": cell("$_BUF_", A=4 + n, Y=3)},
         "netnames": {k: {"hide_name": 0, "bits": [b], "attributes": {}} for k, b in
                      (*names.items(), *((f"w{k}", 4 + k) for k in range(n - 1)))}}
    d = pins.with_pins({"modules": {"fab": m}}, "k")["modules"]["fab"]
    nets = {y: c["connections"] for c in d["cells"].values() for y in c["connections"]["Y"]}
    # T_top = 0: the gates that can still switch, back from the pin, never reach I_top
    val = {names["A_T_top"]: 0}
    typ = {c["connections"]["Y"][0]: c["type"] for c in d["cells"].values()}
    for _ in d["cells"]:
        for y, c in nets.items():
            a, b = val.get(c["A"][0]), val.get(c["B"][0]) if "B" in c else None
            v = {"$_NOT_": None if a is None else 1 - a, "$_BUF_": a, "$_AND_": 0 if 0 in (a, b) else None,
                 "$_OR_": 1 if 1 in (a, b) else None}[typ[y]]
            if v is not None:
                val.setdefault(y, v)
    seen, todo = set(), [d["ports"]["A_PIN"]["bits"][0]]
    while todo:
        y = todo.pop()
        if y in seen or y in val:
            continue
        seen.add(y)
        todo += [x for k in ("A", "B") for x in nets.get(y, {}).get(k, ())]
    assert names["A_I_top"] not in seen, "a released pad's own output reaches its pin"
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "n.json"
        p.write_text(json.dumps({"modules": {"fab": d}}))
        st = fastsim.Stim("L", ["A_EXT", "T"], np.array([(e, 0) for e in (0, 1, 1, 0, 1)], dtype=np.uint8),
                          np.ones(5, dtype=np.uint8), ["A_PIN"], list("01101"))
        assert fastsim.fault_free(fastsim.Netlist("fab", p), [st], 1) == {"L": None}


def check_drivers() -> None:
    old = fr.SR_PULSE, fr.OPTS
    fr.SR_PULSE, fr.OPTS = 1, {"pindir": 1}
    try:
        for n in (4, 28):
            arr = SimpleNamespace(fabric=True, border_in=[f"PAD/{j}" for j in range(n)])
            seen = [pindir.drivers(arr, b) for b in range(8 * n)]
            assert all(b % n not in d and n // 2 - 1 <= len(d) <= n // 2 for b, d in enumerate(seen)), n
            for j in range(n) if n > 4 else ():   # every pad drives in every kind of config (every 4th)
                assert all(any(j in seen[b] for b in range(k, 8 * n, 4)) for k in range(4)), (n, j)
        fr.SR_PULSE = 0
        try:
            pindir.drivers(arr, 0)
        except SystemExit as e:
            assert "reset pulse" in str(e)
        else:
            raise AssertionError("pindir without the reset pulse was not refused")
    finally:
        fr.SR_PULSE, fr.OPTS = old


def main() -> None:
    check_model()
    check_vectors()
    check_tester()
    check_netlist()
    check_released_loop()
    check_drivers()
    print("test_pindir: PASS")


if __name__ == "__main__":
    main()
