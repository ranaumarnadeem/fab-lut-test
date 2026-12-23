#!/usr/bin/env python3
"""Transition faults and burst clocking (fabtest sim --model transition).

1. The programs (stimuli.Program, _clocked): which clocks are at speed, what is read, what is refused.
2. On a local F1 work dir (default this checkout's; SKIP without it), 6 configs routed here:
   - every config passes the fault-free check in every program;
   - the fault list leaves out what cannot switch and the clock network;
   - drop mode gives the detected set of full mode, with and without pruning;
   - the stuck-at grading of the burst program runs, and the run's faultsim/ is untouched;
   - a second call is up to date, another burst has its own directory.
Usage: test_transition.py [--work DIR] [--sample N]
"""
from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import common  # noqa: E402,F401  (src on sys.path)
from common import ROOT  # noqa: E402
from fabtest.sim import stimuli  # noqa: E402
from fabtest.sim.fastsim import fastsim  # noqa: E402

F1 = next(iter(sorted((ROOT / "build" / "fabtest").glob("F1-*"))), ROOT / "build" / "fabtest" / "F1")
OUT = common.TEST_RUNS / "transition"


def programs(fails: list) -> None:
    P = stimuli.Program

    def stim():   # 2 rows of load, 5 clocks (3 rows each), the first one not read
        s = np.array([0, 0] + [0, 0, 0] + [0, 0, 1] * 4, dtype=np.uint8)
        return fastsim.Stim("S", ["c"], np.zeros((17, 1), dtype=np.uint8), s, ["o"], ["1", "2", "3", "4"], n_load=2)
    st = stimuli._clocked(stim(), [2, 3], P("transition", "burst", (2, 3)))
    if st.edge.tolist() != [0, 0, 0, 2, 0, 0, 1, 0, 0, 2, 0, 0, 2, 0, 0, 1, 0]:
        fails.append(f"burst edges {st.edge.tolist()}")
    if st.expected != ["1", "4"] or np.flatnonzero(st.sample).tolist() != [7, 16]:
        fails.append(f"burst reads {st.expected} at {np.flatnonzero(st.sample).tolist()}")
    st = stimuli._clocked(stim(), [1] * 5, P("transition", "free"))
    if st.edge.tolist() != [0, 0] + [0, 2, 0] * 5 or st.expected != ["1", "2", "3", "4"]:
        fails.append("free: every clock at speed, every output read")
    if stimuli._clocked(stim(), [2, 3], P("stuck", "burst", (2, 3))).edge is not None:
        fails.append("stuck-at faults in a burst program have no edges")
    if P("transition", "burst", (2, 3)).clocks(5) != [2, 3, 2, 3, 2]:
        fails.append("the burst lengths take turns")
    dirs = [P().dir, P("transition", "free").dir, P("transition", "burst", (2, 3)).dir, P("stuck", "burst", (2,)).dir]
    if dirs != ["faultsim", "transition/free", "transition/burst-2-3", "transition/burst-2-stuck"]:
        fails.append(f"directories {dirs}")
    for bad in (("transition", "step"), ("stuck", "free"), ("transition", "burst", (1,)), ("transition", "burst", ()), ("delay", "free")):
        try:
            P(*bad)
            fails.append(f"Program{bad} is accepted")
        except SystemExit:
            pass


def fabtest(*args, **env) -> subprocess.CompletedProcess:
    return subprocess.run([str(ROOT / "scripts" / "fabtest"), *map(str, args)], capture_output=True, text=True,
                          env=dict(os.environ, FABTEST_RESULTS=str(OUT), **env))


def detected(d: Path) -> tuple[list, set]:
    rows = [r for p in sorted(d.glob("chunk_*.csv")) for r in csv.DictReader(p.open())]
    return [r["id"] for r in rows], {r["id"] for r in rows if "D" in list(r.values())[3:]}


def end_to_end(fails: list, work: Path, sample: int) -> None:
    base = OUT / work.name
    shutil.rmtree(base, ignore_errors=True)
    r = fabtest("route", "-C", work, "-r", "full", "--configs", 6)
    if r.returncode:
        fails.append(f"route: {r.stderr[-300:]}")
        return
    cfg = base / "full" / "configs.json"
    tr = ("--model", "transition", "--sample", sample, "-j", 2)
    jobs = {"full": ("full", (*tr, "--burst", "2,3"), {}), "drop": ("drop", (*tr, "--burst", "2,3", "--drop"), {}),
            "unpruned": ("unpruned", (*tr, "--burst", "2,3", "--drop"), {"FABTEST_PRUNE": "0"}),
            "free": ("free", (*tr, "--clocking", "free", "--drop"), {}),
            "stuck": ("stuck", ("--clocking", "burst", "--burst", "2", "--drop", "--sample", sample, "-j", 2), {})}
    with ThreadPoolExecutor(3) as ex:
        res = dict(zip(jobs, ex.map(lambda k: fabtest("sim", "-C", work, "-r", jobs[k][0],
                                                      *(() if k == "full" else ("--from", cfg)), *jobs[k][1], **jobs[k][2]), jobs)))
    for k, r in res.items():
        if r.returncode or "6 of 6 configs pass" not in r.stderr:
            fails.append(f"{k}: exit {r.returncode}: {r.stderr[-300:]}")
    if fails:
        return
    d = {k: base / k / p for k, p in (("full", "transition/burst-2-3"), ("drop", "transition/burst-2-3"),
                                      ("unpruned", "transition/burst-2-3"), ("free", "transition/free"),
                                      ("stuck", "transition/burst-2-stuck"))}
    ids, det = detected(d["full"])
    for k in ("drop", "unpruned"):
        if detected(d[k]) != (ids, det):
            fails.append(f"{k}: {len(detected(d[k])[1])} detected, full mode {len(det)}")
    if any((base / k / "faultsim" / "sample.json").exists() for k in jobs):
        fails.append("a burst program wrote into faultsim/")
    left = json.loads((d["full"] / "sample.json").read_text())["left"]
    if set(left) != {"cannot switch", "clock network"} or "not in the list" not in res["full"].stdout:
        fails.append(f"left out: {left}")
    if "up to date" not in fabtest("sim", "-C", work, "-r", "drop", *jobs["drop"][1]).stderr:
        fails.append("a second call simulates again")
    if fabtest("report", "-C", work, "-r", "full", "--model", "transition").stdout != res["full"].stdout:
        fails.append("fabtest report --model transition differs from sim's report")
    print(f"  {len(ids)} faults: {len(det)} detected in bursts, {len(detected(d['free'])[1])} free running; "
          f"{len(detected(d['stuck'])[1])} stuck-at in bursts of 2; left out {left}")


def main() -> None:
    a = sys.argv[1:]
    work = Path(a[a.index("--work") + 1]) if "--work" in a else F1
    fails: list = []
    programs(fails)
    if (work / "synth" / "netlist.json").exists():
        end_to_end(fails, work, int(a[a.index("--sample") + 1]) if "--sample" in a else 1000)
    else:
        print(f"test_transition: end to end SKIP (no work dir {work})")
    for f in fails:
        print("  FAIL " + f)
    print(f"test_transition: {'FAIL' if fails else 'pass'} ({len(fails)} failures)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
