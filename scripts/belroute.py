#!/usr/bin/env python3
"""Re-route single configs of a stored config set (the smallest re-route for an option that
changes routes, e.g. --opt carrytop=1), each from the configs before it, as route --extend
would route it.

  python3 scripts/belroute.py one --work W --from CONFIGS.json --index C --out ONE.json
                                  [--opt KEY=VAL ...]
  python3 scripts/belroute.py merge --from CONFIGS.json --out NEW.json ONE.json ...

one: config C routed again (fab_router.route_all, 1 config, prior = the set's configs 0..C-1,
bias C) with the options of the pass that routed C (configs.json "passes": sr_pulse,
mem_init, chains, opts) and the --opt given on top. The prior configs' items are graded
(route --extend), but the route history and novelty counts of the original sequential run
are not rebuilt, so the result is not the stored config even with no --opt: an arm is
measured against a neutral re-route of the same configs (one with no --opt), not against
the stored set. A config of a pack / tail pass is refused (not routed by route_all). One
config per process: the router keeps options in module globals.
merge: the set with the configs of the ONE.json files in place (and their log entries);
"belroute" in the result lists them with their options.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))


def pass_of(data: dict, c: int) -> dict:
    """The pass entry that routed config c."""
    k = 0
    for p in data.get("passes") or ():
        if c < k + p["configs"]:
            return p
        k += p["configs"]
    raise SystemExit(f"belroute: config {c} is in no pass of the set")


def parse_opts(items: list) -> dict:
    out = {}
    for s in items or ():
        k, _, v = s.partition("=")
        out[k] = int(v) if v.lstrip("-").isdigit() else (v or 1)
    return out


def one(a) -> int:
    from fabtest import pipeline
    from fabtest import spec as specmod
    from fabtest.patterns.config import fab_router as fr
    data = json.loads(Path(a.src).read_text())
    c = a.index
    p = pass_of(data, c)
    if p.get("tail"):
        raise SystemExit(f"belroute: config {c} is from a {p['tail']} pass, not routed by route_all")
    spec = specmod.load(Path(a.work))
    ff = pipeline.model(spec)
    pipeline.apply_caps(ff, spec)
    fr.CHAINS = p.get("chains") or data.get("chains") or 2
    opts = {**(p.get("opts") or {}), **parse_opts(a.opt)}
    fr.OPTS = dict(opts)
    if p.get("sr_pulse") or p.get("mem_init"):
        fr.SR_PULSE = 1
    if p.get("mem_init"):
        fr.MEM_INIT = 1
    t0 = time.time()
    configs, _ow, total, log, _h = fr.route_all(ff, 1, prior=data["configs"][:c],
                                                seed=lambda cfg, b: fr.backbone(cfg, b), idx0=c)
    if not configs:
        raise SystemExit(f"belroute: config {c}: no config routed (no items gained)")
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps({"index": c, "opts": opts, "extra": parse_opts(a.opt),
                                       "sr_pulse": int(bool(fr.SR_PULSE)), "mem_init": int(bool(fr.MEM_INIT)),
                                       "chains": fr.CHAINS, "config": configs[0], "log": log[0],
                                       "seconds": round(time.time() - t0)}, indent=0) + "\n")
    print(f"belroute: config {c} routed again ({', '.join(f'{k}={v}' for k, v in parse_opts(a.opt).items()) or 'neutral'}),"
          f" {time.time() - t0:.0f} s -> {a.out}", flush=True)
    return 0


def merge(a) -> int:
    data = json.loads(Path(a.src).read_text())
    done = []
    for f in a.files:
        o = json.loads(Path(f).read_text())
        c = o["index"]
        if c in {d["index"] for d in done}:
            raise SystemExit(f"belroute: config {c} given twice")
        data["configs"][c] = o["config"]
        if "log" in data and c < len(data["log"]):
            data["log"][c] = o["log"]
        done.append({"index": c, "extra": o.get("extra", {})})
    data["belroute"] = sorted(done, key=lambda d: d["index"])
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(data, indent=0) + "\n")
    print(f"belroute: {len(done)} configs replaced -> {a.out}: {','.join(str(d['index']) for d in data['belroute'])}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("one")
    p.add_argument("--work", required=True)
    p.add_argument("--from", dest="src", required=True)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--opt", action="append", metavar="KEY=VAL")
    p = sub.add_parser("merge")
    p.add_argument("--from", dest="src", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("files", nargs="+")
    a = ap.parse_args()
    return one(a) if a.cmd == "one" else merge(a)


if __name__ == "__main__":
    sys.exit(main())
