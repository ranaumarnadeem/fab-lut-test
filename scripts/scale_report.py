#!/usr/bin/env python3
"""Time and memory of every step against the fabric's size.

  python3 scripts/scale_report.py run PROJECT [--name NAME] [--configs 8] [--sample 2000] [--jobs N]
                                      [--out build/scale]
  python3 scripts/scale_report.py table [--out build/scale]

run: init, synth, route (the recommended suite's options), one config under cProfile, faultsim
with and without --drop, report, each in its own process, into <out>/<name>/ (work dir, results,
steps.json: seconds and peak RSS per step). A step already in steps.json is skipped. table: one
column per fabric measured, with the exponent of the growth in the tile count.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))


def step(d: Path, name: str, cmd: list, env: dict) -> None:
    f = d / "steps.json"
    st = json.loads(f.read_text()) if f.exists() else {}
    if st.get(name, {}).get("exit") == 0:
        return
    t0 = time.time()
    pid = os.fork()
    if pid == 0:
        fd = os.open(d / f"{name}.log", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        os.dup2(fd, 1)
        os.dup2(fd, 2)
        os.execvpe(cmd[0], cmd, env)
    _, status, ru = os.wait4(pid, 0)   # ru: the process and the children it waited for
    st[name] = {"seconds": round(time.time() - t0, 1), "cpu": round(ru.ru_utime + ru.ru_stime, 1),
                "rss_mb": ru.ru_maxrss // 1024, "exit": os.waitstatus_to_exitcode(status)}
    f.write_text(json.dumps(st, indent=1))
    print(f"{d.name} {name}: {st[name]}", flush=True)
    if st[name]["exit"]:
        raise SystemExit(f"{name} failed: {d / (name + '.log')}")


def run(a) -> None:
    from fabtest import config
    proj = Path(a.project).resolve()
    d = Path(a.out).resolve() / (a.name or proj.name)
    d.mkdir(parents=True, exist_ok=True)
    work = d / "work"
    env = dict(os.environ, FABTEST_RESULTS=str(d / "results"))
    ft = str(ROOT / "scripts" / "fabtest")
    jobs = ["--jobs", str(a.jobs)] if a.jobs else []
    ps = config.suite("recommended")["passes"][0]
    ropt = ["--sr-pulse", "--mem-init", "--chains", str(ps["chains"])]
    ropt += [x for k, v in ps["opts"].items() for x in ("--opt", f"{k}={v}")]
    step(d, "init", [ft, "init", str(proj), "--work", str(work)], env)
    step(d, "synth", [ft, "synth", str(work), *jobs], env)
    step(d, "route", [ft, "route", str(work), "--run", "s", "--configs", str(a.configs), *ropt], env)
    step(d, "profile", [sys.executable, "-m", "cProfile", "-o", str(d / "route.prof"), "-m", "fabtest", "route", str(work),
                        "--run", "p", "--configs", "1", *ropt], env)
    cfgs = next((d / "results").glob("*/s/configs.json"))
    fs = ["--sample", str(a.sample), "--configs-from", str(cfgs), *jobs]
    step(d, "faultsim_drop", [ft, "faultsim", str(work), "--run", "d", "--drop", *fs], env)
    step(d, "faultsim_full", [ft, "faultsim", str(work), "--run", "f", *fs], env)
    step(d, "report", [ft, "report", str(work), "--run", "d"], env)


def size(d: Path) -> dict:
    with open(d / "size.json") if (d / "size.json").exists() else open(os.devnull) as f:
        s = f.read()
    if s:
        return json.loads(s)
    from fabtest import spec
    sp = spec.load(d / "work")
    with open(next((d / "work").rglob("faults.csv"))) as f:
        faults = sum(1 for _ in csv.reader(f)) - 1
    out = {"tiles": sum(1 for row in sp.d["grid"] for t in row if t), "faults": faults}
    (d / "size.json").write_text(json.dumps(out))
    return out


def table(a) -> None:
    import pstats
    ds = sorted((d for d in Path(a.out).iterdir() if (d / "steps.json").exists()
                 and next((d / "work").rglob("faults.csv"), None)), key=lambda d: size(d)["tiles"])
    sz = [size(d) for d in ds]
    st = [json.loads((d / "steps.json").read_text()) for d in ds]
    rows = [(k, [s[k] for s in sz]) for k in ("tiles", "faults")]
    for n in ("synth", "route", "faultsim_drop", "faultsim_full", "report"):
        rows.append((f"{n} s", [s.get(n, {}).get("seconds") for s in st]))
        rows.append((f"{n} MB", [s.get(n, {}).get("rss_mb") for s in st]))
    tm = [json.loads(p.read_text()) if (p := next((d / "results").glob("*/s/route_times.json"), None)) else [] for d in ds]
    for k in ("backbone", "covers", "fill", "grade"):
        rows.append((f"  route {k} s/config", [round(sum(c.get(k, 0) for c in t) / len(t), 2) if t else None for t in tm]))
    print(f"{'':28s}" + "".join(f"{d.name:>12s}" for d in ds) + f"{'exponent':>10s}")
    for n, v in rows:
        e = ""
        if len(v) > 1 and v[0] and v[-1] and sz[-1]["tiles"] != sz[0]["tiles"]:
            e = f"{math.log(v[-1] / v[0]) / math.log(sz[-1]['tiles'] / sz[0]['tiles']):.2f}"
        print(f"{n:28s}" + "".join(f"{'-' if x is None else x:>12}" for x in v) + f"{e:>10s}")
    for d in ds:
        if (d / "route.prof").exists():
            print(f"\n{d.name}: one config under cProfile, by own time")
            s = pstats.Stats(str(d / "route.prof"))
            tot = sum(v[2] for v in s.stats.values())
            for (f, ln, fn), v in sorted(s.stats.items(), key=lambda x: -x[1][2])[:12]:
                print(f"  {v[2]:8.1f} s {100 * v[2] / tot:5.1f}%  {v[0]:>10d} calls  {Path(f).name}:{ln} {fn}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run")
    p.add_argument("project")
    p.add_argument("--name")
    p.add_argument("--configs", type=int, default=8)
    p.add_argument("--sample", type=int, default=2000)
    p.add_argument("--jobs", type=int)
    q = sub.add_parser("table")
    for x in (p, q):
        x.add_argument("--out", default=str(ROOT / "build" / "scale"))
    a = ap.parse_args()
    run(a) if a.cmd == "run" else table(a)


if __name__ == "__main__":
    main()
