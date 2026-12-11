#!/usr/bin/env python3
"""Drop mode (faultsim --drop) against full mode, and drop-mode append.

  python3 tests/cli/test_drop.py [--work W] [--configs 4] [--sample 2000]

1. Unit: pipeline._stale and _appends (a strict prefix of cfg_shas in drop mode is an
   append, anything else stays as before) and _prior_cols with more than 99 configs
   (names FF100..).
2. On a local work dir (default this checkout's F1 work dir; SKIP without it):
   the first --configs configs of its run b0_mi24 (or of the first run that has them),
   2,000 sampled faults: full mode and drop mode detect the same set of faults (a fault
   is D in drop mode iff it is D in some column of full mode, and every simulated drop
   cell equals the full-mode cell); half the configs in drop mode then appended to all of
   them gives byte-identical chunks and curve.json to a drop run from scratch.
Runs go to build/tests/drop (FABTEST_RESULTS), not results/.
"""
from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import ROOT, TEST_RUNS  # noqa: E402

OUT = TEST_RUNS / "drop"
F1 = next(iter(sorted((ROOT / "build" / "fabtest").glob("F1-*"))), ROOT / "build" / "fabtest" / "F1")


def unit(fails: list) -> None:
    from fabtest import pipeline
    a, b, c = "a" * 40, "b" * 40, "c" * 40
    base = {"seed": 1, "n": 3, "of": 3, "chunk": 2000, "vectors": 54, "kernel": "k", "drop": True}
    cases = [  # (old shas, new shas, old configs sha, new configs sha, want)
        ([a], [a, b], "x", "y", "append"),
        ([a, b], [a, b], "y", "y", None),
        ([a, b], [a], "y", "x", "inputs"),
        ([a, c], [a, b, c], "x", "y", "inputs"),
        ([b], [a, b], "x", "y", "inputs"),
    ]
    for o, n, co, cn, want in cases:
        got = pipeline._stale({**base, "cfg_shas": o, "configs": co}, {**base, "cfg_shas": n, "configs": cn}, OUT)
        if (got and got[0]) != want:
            fails.append(f"stale (append): {len(o)} -> {len(n)} configs: {got}, want {want}")
    full = {k: v for k, v in base.items() if k != "drop"}
    got = pipeline._stale({**full, "cfg_shas": [a], "configs": "x"}, {**full, "cfg_shas": [a, b], "configs": "y"}, OUT)
    if not got or got[0] != "inputs":
        fails.append(f"stale (append): full mode is never appended to: {got}")
    got = pipeline._stale({**base, "configs": "x"}, {**base, "cfg_shas": [a, b], "configs": "y"}, OUT)
    if not got or got[0] != "inputs":
        fails.append(f"stale (append): an older drop run without cfg_shas is not appended to: {got}")
    # _prior_cols over 101 configs (FF00 .. FF100), one left out
    d = OUT / "unit" / "faultsim"
    shutil.rmtree(d.parent, ignore_errors=True)
    d.mkdir(parents=True)
    names = [f"FF{i:02d}" for i in range(101)]
    faults = [{"id": str(i), "path": f"p{i}", "polarity": "0"} for i in range(3)]
    kept = [n for n in names if n != "FF57"]
    with (d / "chunk_0000.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "path", "polarity", *kept])
        for f in faults:
            w.writerow([f["id"], f["path"], f["polarity"], *["D" if int(f["id"]) == k % 3 else "-" for k in range(100)]])
    shas = [f"{i:040d}" for i in range(102)]
    (d / "configs.json").write_text(json.dumps({"kept": kept, "left_out": ["FF57"], "cfg_shas": shas[:101]}))
    cols = pipeline._prior_cols(d, {"cfg_shas": shas}, faults, [0, 1, 2])
    if len(cols) != 101 or cols[57]["left_out"] is None or cols[100]["name"] != "FF100" \
            or cols[100]["status"] != "".join("D" if i == 99 % 3 else "-" for i in range(3)):
        fails.append(f"prior columns over 100 configs: {len(cols)} columns")
    if pipeline._prior_cols(d, {"cfg_shas": shas[:50]}, faults, [0, 1, 2]):
        fails.append("prior columns: chunks of more configs than the run taken as a prefix")


def fabtest(*args) -> subprocess.CompletedProcess:
    env = dict(os.environ, FABTEST_RESULTS=str(OUT))
    return subprocess.run([str(ROOT / "scripts" / "fabtest"), *map(str, args)], capture_output=True, text=True, env=env)


def rows(d: Path) -> list:
    return [r for p in sorted(d.glob("chunk_*.csv")) for r in csv.DictReader(p.open())]


def end_to_end(fails: list, work: Path, k: int, sample: int) -> None:
    from fabtest.paths import RESULTS
    src = next((p / "configs.json" for p in [RESULTS / work.name / "b0_mi24", *sorted((RESULTS / work.name).glob("*"))]
                if (p / "configs.json").exists() and len(json.loads((p / "configs.json").read_text())["configs"]) >= k),
               None)
    if src is None:
        print(f"test_drop: SKIP end to end (no run of {work.name} with {k} configs)")
        return
    data = json.loads(src.read_text())
    base = OUT / work.name
    shutil.rmtree(base, ignore_errors=True)

    def cfgs(n: int) -> Path:
        p = OUT / f"cfg{n}.json"
        p.write_text(json.dumps({**data, "configs": data["configs"][:n], "log": (data.get("log") or [])[:n]}, indent=0))
        return p
    common = ["--sample", sample, "--seed", 1, "--chunk", sample // 2, "--jobs", 2]
    for run, n, extra in (("full", k, []), ("drop", k, ["--drop"]), ("app", k // 2, ["--drop"])):
        r = fabtest("faultsim", work, "--run", run, "--configs-from", cfgs(n), *common, *extra)
        if r.returncode != 0:
            fails.append(f"faultsim {run}: {r.stdout[-1500:]}{r.stderr[-1500:]}")
            return
    shutil.copy(cfgs(k), base / "app" / "configs.json")   # the run extended (route --extend, pack, tail)
    r = fabtest("faultsim", work, "--run", "app", *common, "--drop")
    if r.returncode != 0 or "append" not in r.stdout:
        fails.append(f"faultsim append: no append ({r.stdout[-1500:]}{r.stderr[-800:]})")
        return
    full, drop = rows(base / "full" / "faultsim"), rows(base / "drop" / "faultsim")
    names = [c for c in full[0] if c not in ("id", "path", "polarity")]
    for f, d in zip(full, drop):
        if any(f[c] == "D" for c in names) != any(d[c] == "D" for c in names) or \
                any(d[c] != "-" and d[c] != f[c] for c in names):
            fails.append(f"drop vs full: fault {f['id']}: {[f[c] for c in names]} / {[d[c] for c in names]}")
            break
    for p in [*sorted((base / "drop" / "faultsim").glob("chunk_*.csv")), base / "drop" / "faultsim" / "curve.json"]:
        q = base / "app" / "faultsim" / p.name
        if not q.exists() or q.read_bytes() != p.read_bytes():
            fails.append(f"append vs scratch: {p.name} differs")
    r = fabtest("faultsim", work, "--run", "app", *common, "--drop")
    if "up to date" not in r.stdout:
        fails.append("append: a second faultsim is not up to date")
    n_full = sum(any(f[c] == "D" for c in names) for f in full)
    print(f"  {k} configs, {len(full)} faults: {n_full} detected in full mode, drop and append the same"
          if not fails else "")


def main() -> None:
    a = sys.argv[1:]
    work = Path(a[a.index("--work") + 1]) if "--work" in a else F1
    k = int(a[a.index("--configs") + 1]) if "--configs" in a else 4
    sample = int(a[a.index("--sample") + 1]) if "--sample" in a else 2000
    fails: list = []
    OUT.mkdir(parents=True, exist_ok=True)
    unit(fails)
    if (work / "synth" / "netlist.json").exists():
        end_to_end(fails, work, k, sample)
    else:
        print(f"test_drop: end to end SKIP (no work dir {work})")
    for f in fails:
        print("  FAIL " + f)
    print(f"test_drop: {'pass' if not fails else 'FAIL'} ({len(fails)} failures)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
