#!/usr/bin/env python3
"""Proof that a model / BEL change leaves a stored run's stimuli and fault simulation as they
were, for scripts/belsim.py --stim-proof (the stimulus code key of the stored run then differs
from this checkout's, though the default path did not change).

  python3 scripts/stimproof.py --work W --base RUN --old-rev REV --out PROOF.json
                               [--sim C,..] [--slice K/N] [--jobs 4]

Two checks, both on RUN's own configs.json (no new marker in it):
  1. stimuli: every config's fastsim.Stim (rows, sample flags, expected values, pin names) is
     built by the code of git revision REV (git archive of src/ and rtl/ into a temp dir, its
     stimulus code key must be RUN's) and by this checkout; their sha1 must be equal per config;
  2. fault simulation: configs --sim (default 4) are simulated by this checkout on the faults
     j % N == K of RUN's sample (--slice, default 0/4), no dropping; every cell RUN has (not
     "-") must be equal.
PROOF.json: base run, its stimulus key, this checkout's key, per-check counts, "equal" (both
checks pass). Exit 0 when equal, 1 otherwise. Stimulus cache off (FABTEST_STIM_CACHE=0).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))


def stim_shas(work: Path, cfg_path: Path) -> dict:
    """code key and sha1 per config of the stimuli of this interpreter's fabtest."""
    from fabtest import pipeline
    from fabtest import spec as specmod
    from fabtest.sim import stimuli
    ff = pipeline.model(specmod.load(work))
    data = json.loads(cfg_path.read_text())
    out = {}
    for c in range(len(data["configs"])):
        st = stimuli.build_stim(ff, data, c)
        h = hashlib.sha1()
        h.update(json.dumps([st.name, list(st.in_names), list(st.out_names), list(st.expected)]).encode())
        h.update(st.rows.tobytes() + str(st.rows.shape).encode() + str(st.rows.dtype).encode())
        h.update(st.sample.tobytes())
        out[str(c)] = h.hexdigest()
    return {"stim": stimuli.code_key(), "shas": out}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--work", required=True)
    ap.add_argument("--base", required=True)
    ap.add_argument("--old-rev")
    ap.add_argument("--out")
    ap.add_argument("--sim", default="")
    ap.add_argument("--slice", default="0/4")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--hash-only", metavar="CONFIGS.json", help=argparse.SUPPRESS)   # the old code's side
    a = ap.parse_args()
    os.environ["FABTEST_STIM_CACHE"] = "0"
    work = Path(a.work)
    if a.hash_only:
        print(json.dumps(stim_shas(work, Path(a.hash_only))))
        return 0
    if not (a.old_rev and a.out):
        ap.error("--old-rev and --out are needed")
    sys.path.insert(0, str(ROOT / "scripts"))
    import belsim
    from fabtest import pipeline
    from fabtest import spec as specmod
    from fabtest.paths import RESULTS
    from fabtest.sim import stimuli
    from fabtest.sim.fastsim import fastsim
    base = belsim.run_path(RESULTS / work.name, a.base)
    meta = json.loads((base / "faultsim" / "sample.json").read_text())
    cfg_path = base / "configs.json"
    proof = {"base": str(base), "base_stim": meta.get("stim"), "new_stim": stimuli.code_key(),
             "old_rev": a.old_rev}
    t0 = time.time()
    # 1. stimuli: old code (git archive) against this checkout
    with tempfile.TemporaryDirectory(prefix="stimproof_") as td:
        arch = subprocess.run(["git", "-C", str(ROOT), "archive", a.old_rev, "src", "rtl", "scripts/stimproof.py"],
                              capture_output=True)
        if arch.returncode != 0:   # REV without this script: src and rtl only, the script from here
            arch = subprocess.run(["git", "-C", str(ROOT), "archive", a.old_rev, "src", "rtl"], capture_output=True)
        if arch.returncode != 0:
            raise SystemExit(f"stimproof: git archive {a.old_rev}: {arch.stderr.decode()[-300:]}")
        subprocess.run(["tar", "-x", "-C", td], input=arch.stdout, check=True)
        (Path(td) / "scripts").mkdir(exist_ok=True)
        me = Path(td) / "scripts" / "stimproof.py"
        me.write_text(Path(__file__).read_text())
        env = dict(os.environ, PYTHONPATH=str(Path(td) / "src"), FABTEST_STIM_CACHE="0", PYTHONDONTWRITEBYTECODE="1")
        r = subprocess.run([sys.executable, str(me), "--work", str(work), "--base", a.base,
                            "--hash-only", str(cfg_path)], capture_output=True, text=True, env=env)
        if r.returncode != 0:
            raise SystemExit(f"stimproof: old code: {r.stderr[-1500:]}")
        old = json.loads(r.stdout.strip().splitlines()[-1])
    new = stim_shas(work, cfg_path)
    diff = sorted(int(c) for c in new["shas"] if new["shas"][c] != old["shas"].get(c))
    proof["stimuli"] = {"old_code_stim": old["stim"], "old_key_is_base": old["stim"] == meta.get("stim"),
                        "configs": len(new["shas"]), "differ": diff, "seconds": round(time.time() - t0)}
    print(f"stimproof: stimuli of {len(new['shas'])} configs, old code {a.old_rev} (key {old['stim'][:8]}, "
          f"base {str(meta.get('stim'))[:8]}) vs this checkout (key {new['stim'][:8]}): {len(diff)} differ {diff[:10]}",
          flush=True)
    # 2. fault simulation of some configs on a slice of the faults, against the stored cells
    t1 = time.time()
    sims = [int(x) for x in a.sim.split(",") if x.strip()]
    k, n = (int(x) for x in a.slice.split("/"))
    rows, cols, _ = belsim.read_chunks(base)
    import csv
    with (work / "synth" / "faults.csv").open() as fh:
        faults = list(csv.DictReader(fh))
    smp = sorted(random.Random(meta["seed"]).sample(range(len(faults)), meta["n"])) if meta["n"] < len(faults) \
        else list(range(meta["n"]))
    if [r[0] for r in rows] != [faults[j]["id"] for j in smp]:
        raise SystemExit("stimproof: the base chunks are not the sample of its sample.json")
    js = [j for j in range(len(rows)) if j % n == k]
    ff = pipeline.model(specmod.load(work))
    data = json.loads(cfg_path.read_text())
    nl = fastsim.Netlist("fabtest", work / "synth" / "netlist.json")
    stims = [stimuli.build_stim(ff, data, c) for c in sims]
    res = belsim.sim(fastsim, nl, stims, [faults[smp[j]] for j in js], a.jobs, pipeline.LIMIT_FACTOR)
    sim_chk = {}
    for st in stims:
        if st.name not in cols:
            sim_chk[st.name] = {"note": "not a kept column of the base"}
            continue
        ci = cols.index(st.name) + 3
        s = res[st.name]
        cmp = [(rows[j][ci], s[t]) for t, j in enumerate(js) if rows[j][ci] != "-"]
        sim_chk[st.name] = {"compared": len(cmp), "differ": sum(x != y for x, y in cmp),
                            "D": sum(x == "D" for x, _ in cmp), "not_stored": len(js) - len(cmp)}
    proof["faultsim"] = {"slice": a.slice, "faults": len(js), "configs": sim_chk, "seconds": round(time.time() - t1)}
    print(f"stimproof: fault simulation, {len(js)} faults ({a.slice}): {sim_chk}", flush=True)
    proof["equal"] = bool(proof["stimuli"]["old_key_is_base"] and not diff and sims and
                          all(v.get("differ") == 0 and v.get("compared", 0) > 0 for v in sim_chk.values()))
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(proof, indent=1))
    print(f"stimproof: equal {proof['equal']} -> {a.out}", flush=True)
    return 0 if proof["equal"] else 1


if __name__ == "__main__":
    sys.exit(main())
