#!/usr/bin/env python3
"""Coverage of a graded run over the nets that have a path to an output pad (read-only).

  PYTHONPATH=src python3 scripts/open_ends.py WORK RUN_DIR

A hardened tile keeps every wire of its layout. At the fabric's border some of them end nowhere
(FrameData_O of the edge tiles, long wires past the last tile): no gate path, through flops and
latches included, leads from them to a pad, so no test detects a fault on them. RTL synthesis
removes most of these nets. Prints how many faults that concerns and the coverage per part
without them."""
from __future__ import annotations

import csv
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

from fabtest import pipeline, spec
from fabtest.sim import stimuli
from fabtest.sim.fastsim import fastsim


def main(work: Path, run: Path) -> None:
    s = spec.load(work)
    nl = fastsim.Netlist("fabtest", work / "synth" / "netlist.json")
    typ = {v: k for k, v in fastsim.TYPES.items()}
    drv = defaultdict(list)
    for i, o in enumerate(nl.out):
        drv[int(o)].append(i)

    def inputs(i: int) -> list[int]:
        t = typ[int(nl.type[i])]
        n = 1 if t in ("$_NOT_", "$_BUF_") else 3 if t.startswith("$_DFF") else 2
        return [int(x[i]) for x in (nl.a, nl.b, nl.c)[:n]]
    st = stimuli.build_stims_at(pipeline.model(s), json.loads((run / "configs.json").read_text()), [0], 1)[0]
    seen = {nl.port_bits[n] for n in st.out_names}
    todo = list(seen)
    while todo:
        for i in drv[todo.pop()]:
            new = [b for b in inputs(i) if b not in seen]
            seen.update(new)
            todo += new
    with (work / "synth" / "faults.csv").open(newline="") as fh:
        path = {f["id"]: nl.net_bit[f["net"]] in seen for f in csv.DictReader(fh)}
    tot, det = Counter(), Counter()
    for p in sorted((run / "faultsim").glob("chunk_*.csv")):
        with p.open(newline="") as fh:
            for r in csv.DictReader(fh):
                for k in ("all", pipeline.part_of(s, r["path"])) if path[r["id"]] else ("no path",):
                    tot[k] += 1
                    det[k] += "D" in r.values()
    print(f"open_ends: {len(path) - sum(path.values())} of {len(path)} faults have no path to an output pad "
          f"({tot['no path']} in the sample, {det['no path']} detected); the others:")
    for k in sorted((k for k in tot if k != "no path"), key=lambda k: (k != "all", -tot[k])):
        print(f"  {k:20s} {tot[k]:6d} sampled: {100 * det[k] / tot[k]:6.2f}%")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    main(Path(sys.argv[1]), Path(sys.argv[2]))
