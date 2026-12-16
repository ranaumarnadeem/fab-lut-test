"""The port logic of the BlockRAMs, graded (fabtest memtest --ports).

Every stuck-at fault of the gates between the fabric and the SRAM macros (the Inst_BlockRAM_k
faults of fabtest synth), one at a time, under config MP0. Simulated: the test engine as gates
on the gates of all BlockRAMs, at the pads' signals (rst_n, start; done, fail, the flags),
without the routing between them. Flops and memory start from a random state, and a read that
meets a write to its word returns a random value; a fault counts as detected when a pad
differs from each of the power-up states.
"""
from __future__ import annotations

import csv
import json
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fabtest.util import atomic_write_json

HERE = Path(__file__).resolve().parent
STATES = (1, 2)
W = 8   # lane words: 511 faults per simulation
# in the engine's netlist: the BlockRAM as a cell without parameters, then as a module again
RAM_GATES = """module fab_bram (
    input wire clk, input wire [7:0] rd_addr, output wire [31:0] rd_data, input wire [7:0] wr_addr,
    input wire [31:0] wr_data, input wire C0, input wire C1, input wire C2, input wire C3, input wire C4, input wire C5
);
    BlockRAM_1KB ram (.clk(clk), .rd_addr(rd_addr), .rd_data(rd_data), .wr_addr(wr_addr), .wr_data(wr_data),
        .C0(C0), .C1(C1), .C2(C2), .C3(C3), .C4(C4), .C5(C5));
endmodule
"""


def stored(work: Path, out: Path, man: dict) -> dict | None:
    from fabtest import synth
    f = out / "ports" / "faults.json"
    r = json.loads(f.read_text()) if f.exists() else None
    return r if r and r["inputs"] == man["inputs"] and synth.netlist_ok(work, r["netlist"]) else None


def netlist(work: Path, out: Path, brams: list[str]) -> Path:
    """ports/netlist.json: memcore of MP0 with the BlockRAM gates of fabtest synth, named as in
    the fabric's netlist (Inst_BlockRAM_k.<net>)."""
    from fabtest import memtest as mt, synth
    d, src, tiles = out / "ports", out / "src" / mt.PORT_TEST, work / "synth" / "tiles"
    d.mkdir(exist_ok=True)
    (d / "ram_gates.v").write_text(RAM_GATES)
    raw = d / "raw.json"
    mt._call([mt._tool("yosys"), "-p", f'read_verilog -sv "{HERE / "ram_box.v"}" "{src / "ports.v"}" "{src / "core.v"}"; '
              "hierarchy -check -top memcore; synth -flatten -noabc -top memcore; dfflegalize -cell $_DFFE_PP_ x; "
              "abc -g AND; opt_clean; setparam -unset K t:fab_bram; delete =A:blackbox; "
              f'read_verilog "{d / "ram_gates.v"}"; read_json "{tiles / f"{mt.RAM}.json"}"; read_json "{tiles / f"{mt.SRAM}.json"}"; '
              f'hierarchy -top memcore; flatten; delete t:$scopeinfo; write_json "{raw}"'], d / "yosys.log", "yosys")
    m = json.loads(raw.read_text())["modules"]["memcore"]
    raw.unlink()
    ram = lambda name: re.sub(r"^t\.g\[(\d+)\]\.ram\.ram\.", lambda x: brams[int(x.group(1))] + ".", name)   # noqa: E731
    m["cells"] = {ram(c): v for c, v in m["cells"].items()}
    # net names: the ports, the nets that the gates of a BlockRAM drive, w<bit> for the rest
    driver = {b: c for c, v in m["cells"].items() for p, d in v["port_directions"].items() if d == "output" for b in v["connections"][p]}
    nn = {p: {"hide_name": 0, "bits": v["bits"], "attributes": {}} for p, v in m["ports"].items()}
    used = {b for v in nn.values() for b in v["bits"]}
    for name, v in m["netnames"].items():
        own = ram(name).split(".", 1)[0] + "."
        if ram(name) != name and not used & set(v["bits"]) and all(driver.get(b, "").startswith(own) for b in v["bits"]):
            nn[ram(name)] = v
    named = {b for v in nn.values() for b in v["bits"]}
    for c in m["cells"].values():
        for b in (b for v in c["connections"].values() for b in v if isinstance(b, int) and b not in named):
            nn[f"w{b}"] = {"hide_name": 0, "bits": [b], "attributes": {}}
    m["netnames"] = nn
    synth._fix_names(m, [{"inst": b, "pins": mt.PINS} for b in brams])
    atomic_write_json(d / "netlist.json", {"creator": "fabtest memtest", "modules": {"memcore": m}})
    return d / "netlist.json"


def grade(spec, work: Path, out: Path, man: dict, jobs: int = 4) -> dict:
    import numpy as np
    from fabtest import memtest as mt, synth
    from fabtest.sim.fastsim import fastsim
    if r := stored(work, out, man):
        return r
    fcsv = work / "synth" / "faults.csv"
    if not fcsv.exists():
        raise SystemExit(f"fabtest memtest --ports: {fcsv} missing: run fabtest synth first")
    t0 = time.time()
    names = man["brams"]
    nl = fastsim.Netlist("memtest_ports", netlist(work, out, names))
    lib = fastsim.build_lib()
    with fcsv.open() as fh:
        faults = [(r["path"], r["net"], int(r["polarity"])) for r in csv.DictReader(fh) if r["path"].split(".", 1)[0] in names]
    items = []
    for _, net, pol in faults:
        b = nl.net_bit.get(net)
        if b is None:
            raise SystemExit(f"fabtest memtest --ports: {fcsv} is from another version of fabtest or of the fabric "
                             f"(no net {net} in the BlockRAM gates): run fabtest synth again")
        items.append((b, pol))

    rows = [tuple(x.split()) for x in (out / "build" / f"{mt.PORT_TEST}.trace").read_text().splitlines()]
    n_out = len(rows[0][1])
    outs = np.array([nl.port_bits[p] for p in ["done", "fail", *(f"bad[{k}]" if n_out > 3 else "bad" for k in range(n_out - 2))]],
                    dtype=np.int32)
    xsrc = [b for p, b in nl.port_bits.items() if p.startswith("XSRC[")]
    ins = np.array([nl.port_bits["clk"], nl.port_bits["rst_n"], nl.port_bits["start"], *xsrc], dtype=np.int32)
    sample = np.tile(np.array([0, 0, 1], dtype=np.uint8), len(rows))
    sample[2] = 0   # the first clock is before the reset: not compared, as in the vectors
    want = np.array([[int(c) for c in o] for _, o in rows[1:]], dtype=np.uint8)
    full = np.uint64(0xFFFFFFFFFFFFFFFF)
    reps = fastsim.collapse(nl, items, set(outs.tolist()))
    left = sorted(set(reps))

    def run(seed: int, ks: list[int]) -> list[int]:
        r = np.random.default_rng(seed)
        stim = np.zeros((3 * len(rows), len(ins)), dtype=np.uint8)
        stim[1::3, 0] = 1
        stim[:, 1:3] = np.array([[int(c) for c in i] for i, _ in rows], dtype=np.uint8).repeat(3, 0)
        stim[:, 3:] = r.integers(0, 2, (len(rows), len(xsrc)), dtype=np.uint8).repeat(3, 0)
        h = np.where(r.integers(0, 2, len(nl.st_net)).astype(bool)[:, None], full, np.uint64(0)).repeat(W, 1).copy()
        res, gold = np.zeros(64 * W, dtype=np.uint8), np.zeros(want.size, dtype=np.uint8)
        rc = fastsim.kernel(lib, nl, W, ins, stim, sample, outs, [items[k][0] for k in ks], [items[k][1] for k in ks], res, gold,
                            200 * nl.n_cells, init=(nl.st_net, h, ~h, np.full(h.shape, full, dtype=np.uint64)))
        if rc != 0 or not (gold.reshape(-1, n_out) == want).all():
            raise SystemExit(f"fabtest memtest --ports: without a fault the gates differ from {mt.PORT_TEST}'s vectors")
        return [k for k, v in zip(ks, res[1:].tolist()) if v & 1]

    size = 64 * W - 1
    for seed in STATES:
        with ThreadPoolExecutor(jobs) as ex:
            left = sorted(k for got in ex.map(lambda i: run(seed, left[i:i + size]), range(0, len(left), size)) for k in got)
    ok = set(left)
    det = [r in ok for r in reps]
    n, d = Counter(p.split(".", 1)[0] for p, _, _ in faults), Counter(p.split(".", 1)[0] for (p, _, _), x in zip(faults, det) if x)
    res = {"inputs": man["inputs"], "netlist": synth.netlist_key(work), "faults": len(faults), "detected": sum(det), "states": len(STATES),
           "seconds": round(time.time() - t0), "brams": {m: {"faults": n[m], "detected": d[m]} for m in names},
           "missed": [[p, pol] for (p, _, pol), x in zip(faults, det) if not x]}
    atomic_write_json(out / "ports" / "faults.json", res, indent=1)
    return res
