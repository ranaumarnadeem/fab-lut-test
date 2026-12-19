#!/usr/bin/env python3
"""How much would reading the flip-flops back add? Of the sampled faults a run misses, the ones
that leave a definite wrong value in some flip-flop at the end of a config (a readback of the
state after the config's vectors would see them), per tile type. The BlockRAM SRAM cells are
left out (no readback reaches them); LUT4AB flops are what a configuration-only scan chain
could read, the others need readback hardware.

  python3 scripts/readback_estimate.py <work dir> <run dir> [--jobs 8]
"""
import csv, json, sys, time
import numpy as np
from collections import Counter
from pathlib import Path
from fabtest import spec as specmod
from fabtest.model.generic import GenericFabric
from fabtest.sim import stimuli as rf
from fabtest.sim.fastsim import fastsim
W, RUN = Path(sys.argv[1]), Path(sys.argv[2])
JOBS = int(sys.argv[sys.argv.index("--jobs") + 1]) if "--jobs" in sys.argv else 8
t0 = time.time()
rows = [r for p in sorted((RUN / "faultsim").glob("chunk_*.csv")) for r in csv.DictReader(p.open())]
cfgs = [c for c in rows[0] if c not in ("id", "path", "polarity")]
miss = [r for r in rows if not any(r[c] == "D" for c in cfgs)]
print(len(rows), "sampled,", len(miss), "missed;", len(cfgs), "configs", flush=True)
fl = {}
with (W / "synth" / "faults.csv").open() as fh:
    want = {r["id"] for r in miss}
    for r in csv.DictReader(fh):
        if r["id"] in want:
            fl[r["id"]] = r
faults = [fl[r["id"]] for r in miss]
nl = fastsim.Netlist("fabtest", W / "synth" / "netlist.json")
typ = nl.type
dff = [i for i in range(len(nl.cell_names)) if typ[i] == 5]
kind = Counter()
names = []
import re
tt = lambda n: re.sub(r"^Tile_X\d+Y\d+_", "", n.split(".")[0])   # noqa: E731
for i in dff:
    n = nl.cell_names[i]
    if "memory_cell" in n:
        continue   # the BlockRAM SRAM model: not reachable by a readback
    net = int(nl.out[i])
    nm = f"RB:{net}"
    nl.port_bits[nm] = net
    names.append((nm, n))
    kind[tt(n)] += 1
print(len(names), "flip-flops read back (SRAM cells left out); by tile:", kind.most_common(12), flush=True)
s = specmod.load(W); ff = GenericFabric(s)
data = json.loads((RUN / "configs.json").read_text())
kept = json.loads((RUN / "faultsim" / "configs.json").read_text())["kept"]
idx = [int(n[2:]) for n in kept]
seen_pad, seen_rb = set(), {}
for b in range(0, len(idx), 8):
    group = idx[b:b + 8]
    stims = rf.build_stims_at(ff, data, group, JOBS)
    extra = []
    for st in stims:
        last = np.zeros(len(st.sample), dtype=np.uint8)
        last[np.flatnonzero(st.sample)[-1]] = 1
        extra.append(fastsim.Stim(st.name + "_rb", st.in_names, st.rows, last, [n for n, _ in names], None))
    _, got = fastsim.run_faults("fabtest", stims + extra, faults, JOBS, nl=nl, quiet=True, limit_factor=200)
    for f, g in zip(faults, got):
        for st in stims:
            if g.get(st.name) == "D":
                seen_pad.add(f["id"])
            if g.get(st.name + "_rb") == "D":
                seen_rb.setdefault(f["id"], st.name)
    print(f"configs {b + len(group)} of {len(idx)}: pads {len(seen_pad)}, readback {len(seen_rb)} ({time.time() - t0:.0f} s)", flush=True)
only_rb = [f for f in faults if f["id"] in seen_rb and f["id"] not in seen_pad]
print("missed", len(faults), "| now seen at the pads (another code version)", len(seen_pad),
      "| seen by a readback of the flip-flops", len(seen_rb), "| readback only", len(only_rb))
part = lambda f: f["path"].split(".")[0]   # noqa: E731
print("readback-only by tile type:", Counter(tt(f["path"]) for f in only_rb).most_common(10))
