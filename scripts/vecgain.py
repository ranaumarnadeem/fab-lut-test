#!/usr/bin/env python3
"""Per-config view of a zero-churn vector experiment (read-only): two runs of the same configs
on the same fault sample, other vectors.

  python3 scripts/vecgain.py --work W --base RUN_A --run RUN_B [--exclude FF11,FF14,FF17]
                             [--x TRACKCMP.json] [--json out.json]

Prints coverage of all sampled faults and of the fabric without memories (trackcmp's
Classifier), for all configs and without the --exclude configs (both runs must be full-mode
fault simulations for that: in drop mode a fault is not simulated past its first detection);
then per config: detections in A and B (first detections in config order), the faults B gains
over A that this config detects in B ("gain"), those it alone detects ("only"), and with --x
(a trackcmp --json of the same pair) the pad X share (gates, else model) of the config in A,
with the correlation of gain and X over the configs.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for p in (ROOT / "src", ROOT / "scripts"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))


def pearson(xs: list, ys: list) -> float | None:
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    sy = math.sqrt(sum((y - my) ** 2 for y in ys))
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy) if sx and sy else None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--work", required=True)
    ap.add_argument("--base", required=True)
    ap.add_argument("--run", required=True)
    ap.add_argument("--exclude", default="")
    ap.add_argument("--x")
    ap.add_argument("--json")
    a = ap.parse_args()
    import trackcmp as tc
    from fabtest import spec as specmod
    from fabtest.paths import RESULTS
    work = Path(a.work)
    spec = specmod.load(work)
    ra, rb = tc.run_path(RESULTS / work.name, a.base), tc.run_path(RESULTS / work.name, a.run)
    A, ca, da = tc.load_rows(ra)
    B, cb, db = tc.load_rows(rb)
    if set(A) != set(B) or ca != cb:
        raise SystemExit("vecgain: the runs differ in fault sample or config columns")
    excl = {c for c in a.exclude.split(",") if c}
    if excl and (da or db):
        raise SystemExit("vecgain: --exclude needs full-mode runs (faultsim without --drop)")
    if excl - set(ca):
        raise SystemExit(f"vecgain: no config {', '.join(sorted(excl - set(ca)))}")
    ids = sorted(A)
    cl = tc.Classifier(spec, work, set(ids))
    nm = [i for i in ids if cl.memory(i) is None]
    keep = [k for k, c in enumerate(ca) if c not in excl]

    def det(rows, i, cols) -> bool:
        return any(rows[i][2][k] == "D" for k in cols)
    allc = list(range(len(ca)))
    out: dict = {"base": ra.name, "run": rb.name, "faults": len(ids), "exclude": sorted(excl)}
    L = [f"vecgain: {ra.name} -> {rb.name}, {len(ids)} faults, {len(ca)} configs"]
    for tag, cols in (("all configs", allc),) + ((("without " + ",".join(sorted(excl)), keep),) if excl else ()):
        e = {}
        for sub, fs in (("all", ids), ("without_memories", nm)):
            xa = sum(det(A, i, cols) for i in fs)
            xb = sum(det(B, i, cols) for i in fs)
            g = sum(1 for i in fs if det(B, i, cols) and not det(A, i, cols))
            lo = sum(1 for i in fs if det(A, i, cols) and not det(B, i, cols))
            z = (g - lo) / math.sqrt(g + lo) if g + lo else 0.0
            e[sub] = {"faults": len(fs), "base": xa, "run": xb, "base_pct": round(100 * xa / len(fs), 3),
                      "run_pct": round(100 * xb / len(fs), 3), "gained": g, "lost": lo, "net": g - lo, "z": round(z, 2)}
            L.append(f"  {tag:28s} {sub:17s} {100 * xa / len(fs):6.2f}% -> {100 * xb / len(fs):6.2f}%  "
                     f"({xb - xa:+d}: gained {g}, lost {lo}, z {z:+.2f})")
        out[tag] = e
    xmap = {}
    if a.x:
        j = json.loads(Path(a.x).read_text())
        for c in j["pairs"][0]["base_configs"].get("x", []):
            xmap[c["config"]] = c.get("x_gates") if c.get("x_gates") is not None else c.get("x_model")
    gained = [i for i in ids if B[i][1] and not A[i][1]]
    first_a, first_b = [0] * len(ca), [0] * len(ca)
    for rows, first in ((A, first_a), (B, first_b)):
        for i in ids:
            k = next((k for k, v in enumerate(rows[i][2]) if v == "D"), None)
            if k is not None:
                first[k] += 1
    L.append(f"  {'config':7s} {'D A':>6s} {'D B':>6s} {'1st A':>6s} {'1st B':>6s} {'gain':>5s} {'only':>5s} {'X A':>7s}")
    per = []
    for k, c in enumerate(ca):
        dA = sum(A[i][2][k] == "D" for i in ids)
        dB = sum(B[i][2][k] == "D" for i in ids)
        g = sum(B[i][2][k] == "D" for i in gained)
        only = sum(1 for i in gained if B[i][2][k] == "D" and sum(v == "D" for v in B[i][2]) == 1)
        per.append({"config": c, "d_base": dA, "d_run": dB, "first_base": first_a[k], "first_run": first_b[k],
                    "gain": g, "only": only, "x_base": xmap.get(c)})
        L.append(f"  {c:7s} {dA:6d} {dB:6d} {first_a[k]:6d} {first_b[k]:6d} {g:5d} {only:5d} "
                 f"{str(xmap.get(c, '-')):>7s}" + ("  excluded" if c in excl else ""))
    out["per_config"] = per
    if xmap:
        pts = [(p["x_base"], p["gain"], p["d_run"] - p["d_base"]) for p in per if p["x_base"] is not None]
        r1 = pearson([p[0] for p in pts], [p[1] for p in pts])
        r2 = pearson([p[0] for p in pts], [p[2] for p in pts])
        out["corr_x_gain"], out["corr_x_ddelta"] = r1, r2
        L.append(f"  correlation of pad X (A) with gain: {r1 if r1 is None else round(r1, 3)}, "
                 f"with D(B) - D(A): {r2 if r2 is None else round(r2, 3)}  ({len(pts)} configs)")
    print("\n".join(L))
    if a.json:
        Path(a.json).write_text(json.dumps(out, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
