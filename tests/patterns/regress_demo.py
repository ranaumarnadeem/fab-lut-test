#!/usr/bin/env python3
"""Regression gates on the FABulous demo fabric (fabtest plan, P0).

  python3 tests/patterns/regress_demo.py --level R0 [--record]   stimulus hashes, grade counts (seconds)
  python3 tests/patterns/regress_demo.py --level R1 [--record]   fault statuses (about 15 min)
  python3 tests/patterns/regress_demo.py --level R2 [--record]   routing of configs 0, 1 (about 25 min)

R0: for two stored configs of each of the four config sets (MULADD, RegFile, BRAM v2, BRAM v3)
on the fabric with its BlockRAMs, the SHA1 of the clocked stimulus (rows, sample flags,
expected strings) and of the model-level grade (items shown per mux code) match
tests/golden/demo_r0.json. The config sets: tests/golden/configs/<set>.json.
R1: the same configs on the demo's fabtest netlist (WORK/synth, fabtest synth first): the
fault-free lane equals the model, and 10000 faults (random.Random(1) over faults.csv; the
ids are stable across syntheses) get the statuses of tests/golden/demo_r1.json (per set and
config a SHA1 of the statuses in sample order, and their counts).
With --spec WORK, R0 / R2 build the model from that fabtest spec and R1 runs on that work dir
(default: the demo's).
R2: configs 0 and 1 routed from scratch (v3 recipe: --bram, 2 chains) give the selects of
tests/golden/demo_r2.json.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import ROOT  # noqa: E402,F401

from common import SETS, SKIP, demo_work  # noqa: E402

PICK = [0, 1]
SPEC = None   # --spec: a fabtest work dir (the model from the FABulous project copy)
GOLD = ROOT / "tests" / "golden"


def _sha(*parts) -> str:
    h = hashlib.sha1()
    for p in parts:
        h.update(p if isinstance(p, bytes) else str(p).encode())
    return h.hexdigest()


def _fabric():
    """FullFabric of the demo with its BlockRAMs; from a fabtest spec when --spec is given."""
    from fabtest.model import fullfabric
    spec = None
    if SPEC:
        from fabtest import spec as specmod
        spec = specmod.load(Path(SPEC))
    return fullfabric.FullFabric(bram=True, spec=spec)


def r0(record: bool) -> bool:
    from fabtest.model import fabric
    from fabtest.sim import stimuli as rf
    ff = _fabric()
    inv = {ff.tn(t): t for t in ff.tiles}
    got = {}
    for name, path in SETS.items():
        data = json.loads(path.read_text())
        stims = rf.build_stims(ff, path, only=PICK, quiet=True)
        for c, st in zip(PICK, stims):
            sels = {inv[n]: s for n, s in data["configs"][c].items()}
            for t in ff.tiles:
                sels.setdefault(t, {})
            shown = fabric.grade(ff, sels)
            g = sorted((ff.tn(t), o, k, len(v)) for (t, o, k), v in shown.items() if v)
            got[f"{name}:{c}"] = {"stim": _sha(st.rows.tobytes(), st.sample.tobytes(), "\n".join(st.expected)),
                                  "grade": _sha(json.dumps(g)), "items": sum(x[3] for x in g)}
    return _compare("demo_r0.json", got, record)


def r1(record: bool) -> bool:
    from collections import Counter
    from fabtest import project, spec as specmod, synth
    from fabtest.model import fullfabric
    from fabtest.sim.fastsim import fastsim
    from fabtest.sim import stimuli as rf
    t0 = time.time()
    work = Path(SPEC) if SPEC else demo_work()
    if not (work / "synth" / "faults.csv").exists():
        print(f"R1 SKIP: no netlist in {work} (fabtest synth first)")
        return None
    if not project.stamp_ok(work, "synth", synth.stamp_hash(work)):   # other fault ids: another sample
        print(f"R1 FAIL: the netlist in {work} is out of date: fabtest synth {work} first")
        return False
    ff = fullfabric.FullFabric(bram=True, spec=specmod.load(work))
    stims = {name: rf.build_stims(ff, path, only=PICK, quiet=True) for name, path in SETS.items()}
    del ff
    with (work / "synth" / "faults.csv").open() as fh:
        faults = list(csv.DictReader(fh))
    fl = [faults[j] for j in sorted(random.Random(1).sample(range(len(faults)), 10000))]
    del faults
    nl = fastsim.Netlist("fabtest", work / "synth" / "netlist.json")
    got = {}
    for name, sts in stims.items():
        for st in sts:   # fault-free lane = model (raises otherwise)
            fastsim.Engine(nl, [st], W=1, limit_factor=200).run_batch([])
        cfgs, stat = fastsim.run_faults("fabtest", sts, fl, 4, limit_factor=200, nl=nl, quiet=True)
        for c in cfgs:
            col = [s[c] for s in stat]
            got[f"{name}:{c}"] = {"statuses": _sha("\n".join(col)), **dict(sorted(Counter(col).items()))}
            print(f"  R1 {name} {c}: {dict(sorted(Counter(col).items()))}", flush=True)
    ok = _compare("demo_r1.json", got, record)
    print(f"R1 ({time.time() - t0:.0f} s)")
    return ok


def r2(record: bool) -> bool:
    from fabtest.patterns.config import fab_router as fr
    ff = _fabric()
    fr.CHAINS = 2
    configs, _, total, log, _ = fr.route_all(ff, 2, verbose=False,
                                             seed=lambda cfg, b: fr.backbone(cfg, b))
    got = {f"cfg{c}": {"sels": _sha(json.dumps(cf, sort_keys=True)), "gain": log[c]["gain"]}
           for c, cf in enumerate(configs)}
    got["total"] = total
    return _compare("demo_r2.json", got, record)


def _compare(fname: str, got: dict, record: bool) -> bool:
    path = GOLD / fname
    if record:
        GOLD.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(got, indent=1, sort_keys=True) + "\n")
        print(f"recorded {path.relative_to(ROOT)} ({len(got)} entries)")
        return True
    want = json.loads(path.read_text())
    diff = [k for k in sorted(set(want) | set(got)) if want.get(k) != got.get(k)]
    for k in diff:
        print(f"  differs: {k}: golden {want.get(k)} now {got.get(k)}")
    print(f"{fname}: {'pass' if not diff else 'FAIL'} ({len(want)} entries)")
    return not diff


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--level", choices=["R0", "R1", "R2"], default="R0")
    ap.add_argument("--record", action="store_true", help="write the golden instead of comparing")
    ap.add_argument("--spec", help="fabtest work dir: build the model from its spec")
    a = ap.parse_args()
    global SPEC
    SPEC = a.spec
    ok = {"R0": lambda: r0(a.record), "R1": lambda: r1(a.record), "R2": lambda: r2(a.record)}[a.level]()
    sys.exit(SKIP if ok is None else 0 if ok else 1)


if __name__ == "__main__":
    main()
