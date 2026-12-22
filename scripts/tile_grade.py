#!/usr/bin/env python3
"""Exact coverage of one tile type's faults (every fault in its tiles, no sample) by a run's
configs, for gaps too small to show on the 10k sample (e.g. the W_IO registered pad inputs).
Writes <out>.csv (id, path, polarity, status: D detected by some config, P / U otherwise, the
first detecting config) for a paired comparison of two runs.

  python3 scripts/tile_grade.py <work dir> <run dir> --type W_IO [--jobs 8] [--out file]
                                [--only prior.csv] [--from N]

--only prior.csv: only the faults another grade left undetected (status other than D);
--from N: only the run's configs from index N (e.g. the configs an extension added to the
run that prior.csv graded).
"""
import csv
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path

from fabtest import spec as specmod
from fabtest.model.generic import GenericFabric
from fabtest.sim import stimuli as rf
from fabtest.sim.fastsim import fastsim


def arg(k, d=None):
    return sys.argv[sys.argv.index(k) + 1] if k in sys.argv else d


W, RUN = Path(sys.argv[1]), Path(sys.argv[2])
TYPE, JOBS = arg("--type", "W_IO"), int(arg("--jobs", 8))
OUT = Path(arg("--out", RUN / f"tile_grade_{TYPE}"))
t0 = time.time()
pat = re.compile(rf"^Tile_X\d+Y\d+_{re.escape(TYPE)}\.")
with (W / "synth" / "faults.csv").open() as fh:
    faults = [r for r in csv.DictReader(fh) if pat.match(r["path"])]
if arg("--only"):
    with open(arg("--only")) as fh:
        left = {r["id"] for r in csv.DictReader(fh) if r["status"] != "D"}
    faults = [f for f in faults if f["id"] in left]
print(len(faults), f"faults in the {TYPE} tiles", flush=True)
nl = fastsim.Netlist("fabtest", W / "synth" / "netlist.json")
s = specmod.load(W)
ff = GenericFabric(s)
data = json.loads((RUN / "configs.json").read_text())
fs = RUN / "faultsim" / "configs.json"
idx = [int(n[2:]) for n in json.loads(fs.read_text())["kept"]] if fs.exists() else \
    list(range(len(data["configs"])))
idx = [i for i in idx if i >= int(arg("--from", 0))]
best = {f["id"]: ("U", "") for f in faults}
rank = {"D": 2, "P": 1}
for b in range(0, len(idx), 8):
    group = idx[b:b + 8]
    stims = rf.build_stims_at(ff, data, group, JOBS)
    _, got = fastsim.run_faults("fabtest", stims, faults, JOBS, nl=nl, quiet=True, limit_factor=200)
    for f, g in zip(faults, got):
        for st in stims:
            c = g.get(st.name, "U")
            if rank.get(c, 0) > rank.get(best[f["id"]][0], 0):
                best[f["id"]] = (c, st.name)
    n = Counter(v[0] for v in best.values())
    print(f"configs {b + len(group)} of {len(idx)}: D {n['D']} of {len(faults)} ({time.time() - t0:.0f} s)", flush=True)
with OUT.with_suffix(".csv").open("w", newline="") as fh:
    w = csv.writer(fh)
    w.writerow(["id", "path", "polarity", "status", "config"])
    for f in faults:
        w.writerow([f["id"], f["path"], f["polarity"], *best[f["id"]]])
n = Counter(v[0] for v in best.values())
print(f"{TYPE}: {n['D']} of {len(faults)} detected ({100 * n['D'] / len(faults):.2f}%), P {n['P']}, "
      f"U {len(faults) - n['D'] - n['P']}; {OUT.with_suffix('.csv')}")
