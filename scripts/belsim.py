#!/usr/bin/env python3
"""Fault simulation of the configs a config set changes against a stored run (paired, zero
churn elsewhere): only the changed configs are simulated, the rest is the stored run's.

  python3 scripts/belsim.py --work W --base RUN --configs NEW.json --out RUNDIR
                            [--jobs 4] [--also C,..] [--stim-proof PROOF.json]

RUN: a run dir (or a run name in results/<fabric>/) with a finished fault simulation of the
same number of configs (drop mode or full). NEW.json: that run's configs with some of them
changed (scripts/belmark.py overlays, scripts/belroute.py re-routes); a config is changed
when its JSON (sorted keys) differs. Each changed config keeps its index (a stimulus depends
on its config and its index: XOR / XNOR, reset values, frame order). Steps:
  1. the changed configs' stimuli, the fault-free check (fastsim.fault_free; a config that
     fails it is left out of the new run, as faultsim would);
  2. every sampled fault of RUN's sample on every changed config, no dropping;
  3. fill (drop-mode RUN only): a fault whose first detection in RUN is in a changed config
     and that no changed config detects now was not simulated ("-") on the unchanged
     configs after it: it is simulated there, so the new run's D / not-D is exact;
  4. RUNDIR: configs.json (NEW.json), faultsim/ chunks in RUN's layout (changed columns new,
     unchanged columns RUN's with the fill cells), sample.json (RUN's, with "configs" of
     NEW.json and a "belsim" entry), configs.json (kept / left out), belsim.json.
The inputs must match RUN's sample.json (netlist, kernel, FASTSIM_OSC, stimulus code key,
random vectors), else it stops: the stored columns would not be those of this code.
--stim-proof PROOF.json: the one override. A model / BEL change (e.g. a new opt-in marker)
changes the stimulus code key while the default path stays as it was; PROOF.json
(scripts/stimproof.py on RUN: every config's stimulus of the old code equal to this code's, and
some configs fault-simulated again on a slice of the faults equal to RUN's cells) lets a key
mismatch pass when it names RUN, RUN's key and this code's key and says equal. Only the
stimulus key; every other mismatch still stops. The new run's sample.json keeps this code's
key and records the proof ("belsim" "stim_proof").
--also: unchanged configs simulated as well (all faults) and compared with RUN's cells
where RUN has them (a check of this script; their columns stay RUN's).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import random
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))


def run_path(results: Path, r: str) -> Path:
    p = Path(r)
    if (p / "configs.json").exists():
        return p
    p = results / r
    if not (p / "configs.json").exists():
        raise SystemExit(f"belsim: no run {r}")
    return p


def read_chunks(run: Path) -> tuple[list, list, dict]:
    """(rows: [id, path, polarity, cells...] in chunk order, column names, chunk sizes)."""
    rows, cols, sizes = [], None, {}
    for p in sorted((run / "faultsim").glob("chunk_*.csv")):
        with p.open() as fh:
            r = csv.reader(fh)
            head = next(r)
            if cols is None:
                cols = head[3:]
            elif head[3:] != cols:
                raise SystemExit(f"belsim: {p} has other columns than the first chunk")
            n0 = len(rows)
            rows.extend(r)
            sizes[p.name] = len(rows) - n0
    if not rows:
        raise SystemExit(f"belsim: {run} has no fault simulation")
    return rows, cols, sizes


def sim(fastsim, nl, stims, faults, jobs, lf) -> dict:
    """name -> status string over faults (run_faults, no dropping)."""
    if not stims or not faults:
        return {st.name: "" for st in stims}
    _, stat = fastsim.run_faults("fabtest", stims, faults, jobs, limit_factor=lf, nl=nl, quiet=True)
    return {st.name: "".join(s[st.name] for s in stat) for st in stims}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--work", required=True)
    ap.add_argument("--base", required=True)
    ap.add_argument("--configs", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--also", default="")
    ap.add_argument("--stim-proof", metavar="PROOF.json",
                    help="accept a stimulus code key mismatch proven harmless (scripts/stimproof.py)")
    a = ap.parse_args()
    from fabtest import pipeline, synth
    from fabtest import spec as specmod
    from fabtest.paths import RESULTS
    from fabtest.sim import stimuli
    from fabtest.sim.fastsim import fastsim
    work = Path(a.work)
    spec = specmod.load(work)
    base = run_path(RESULTS / work.name, a.base)
    out = Path(a.out)
    if out.resolve() == base.resolve():
        raise SystemExit("belsim: --out is the base run")
    meta = json.loads((base / "faultsim" / "sample.json").read_text())
    now = {"netlist": synth.netlist_key(work), "kernel": fastsim.kernel_key(),
           "osc": os.environ.get("FASTSIM_OSC", "kill"), "stim": stimuli.code_key(),
           "vectors": spec.cfg["vectors"]["random"], "limit_factor": pipeline.LIMIT_FACTOR}
    bad = {k: (meta.get(k), v) for k, v in now.items() if k in meta and meta[k] != v}
    proof = None
    if a.stim_proof and set(bad) == {"stim"}:
        proof = json.loads(Path(a.stim_proof).read_text())
        ok = (proof.get("equal") is True and proof.get("base_stim") == meta["stim"]
              and proof.get("new_stim") == now["stim"] and Path(proof.get("base", "")).resolve() == base.resolve())
        if not ok:
            raise SystemExit(f"belsim: {a.stim_proof} is no proof for {base.name} with this code "
                             f"(equal {proof.get('equal')}, base {proof.get('base')}, keys {proof.get('base_stim')} "
                             f"-> {proof.get('new_stim')}; need {meta['stim']} -> {now['stim']})")
        print(f"belsim: stimulus code key {meta['stim'][:8]} -> {now['stim'][:8]} accepted by {a.stim_proof}: "
              f"stimuli of {proof['stimuli']['configs']} configs equal to those of {proof.get('old_rev')}, "
              f"fault simulation {proof['faultsim']['configs']} on {proof['faultsim']['faults']} faults", flush=True)
        bad = {}
    if bad:
        raise SystemExit(f"belsim: {base.name} was simulated from other inputs: {bad}")
    bdata = json.loads((base / "configs.json").read_text())
    ndata = json.loads(Path(a.configs).read_text())
    if len(bdata["configs"]) != len(ndata["configs"]):
        raise SystemExit("belsim: the config sets differ in length")
    bsha, nsha = pipeline.cfg_shas(bdata), pipeline.cfg_shas(ndata)
    changed = [c for c in range(len(nsha)) if nsha[c] != bsha[c]]
    also = sorted({int(x) for x in a.also.split(",") if x.strip()} - set(changed))
    rows, cols, sizes = read_chunks(base)
    col_ix = {nm: int(nm[2:]) for nm in cols}
    with (work / "synth" / "faults.csv").open() as fh:
        faults = list(csv.DictReader(fh))
    n = meta["n"]
    smp = sorted(random.Random(meta["seed"]).sample(range(len(faults)), n)) if n < len(faults) else list(range(n))
    if [r[0] for r in rows] != [faults[j]["id"] for j in smp]:
        raise SystemExit("belsim: the base chunks are not the sample of its sample.json")
    fl = [faults[j] for j in smp]
    drop = bool(meta.get("drop"))
    print(f"belsim: {base.name} (seed {meta['seed']}, {n} faults, {'drop' if drop else 'full'} mode), "
          f"{len(changed)} changed configs: {','.join(map(str, changed))}", flush=True)
    t0 = time.time()
    ff = pipeline.model(spec)
    nl = fastsim.Netlist("fabtest", work / "synth" / "netlist.json")
    stims = [stimuli.build_stim(ff, ndata, c) for c in changed]
    ffr = fastsim.fault_free(nl, stims, a.jobs)
    left = {st.name: ffr[st.name] for st in stims if ffr[st.name] is not None}
    for nm, e in left.items():
        print(f"  left out {nm}: {e}", flush=True)
    keep = [st for st in stims if st.name not in left]
    new = sim(fastsim, nl, keep, fl, a.jobs, pipeline.LIMIT_FACTOR)
    print(f"belsim: {len(keep)} of {len(stims)} changed configs pass the fault-free check, simulated on "
          f"{n} faults ({time.time() - t0:.0f} s)", flush=True)
    chk = {}
    if also:
        t1 = time.time()
        ast = [stimuli.build_stim(ff, bdata, c) for c in also]
        ares = sim(fastsim, nl, ast, fl, a.jobs, pipeline.LIMIT_FACTOR)
        for nm, s in ares.items():
            k = cols.index(nm) + 3 if nm in cols else None
            if k is None:
                chk[nm] = {"note": "not a kept column of the base"}
                continue
            cmp = [(r[k], s[j]) for j, r in enumerate(rows) if r[k] != "-"]
            chk[nm] = {"compared": len(cmp), "differ": sum(x != y for x, y in cmp),
                       "D_differ": sum((x == "D") != (y == "D") for x, y in cmp)}
        print(f"belsim: --also check ({time.time() - t1:.0f} s): {chk}", flush=True)
    # fill: first detection in a changed config, no changed config detects it now
    chg = set(changed)
    kept_new = [nm for nm in (st.name for st in keep)]
    fill_j, need = [], set()
    for j, r in enumerate(rows):
        cells = r[3:]
        first = next((col_ix[nm] for nm, v in zip(cols, cells) if v == "D"), None)
        if first is None or first not in chg or any(new[nm][j] == "D" for nm in kept_new):
            continue
        todo = [col_ix[nm] for nm, v in zip(cols, cells) if v == "-" and col_ix[nm] not in chg]
        if todo:
            fill_j.append(j)
            need.update(todo)
    fill = {}
    if drop and fill_j:
        t1 = time.time()
        fst = [stimuli.build_stim(ff, bdata, c) for c in sorted(need)]
        fres = sim(fastsim, nl, fst, [fl[j] for j in fill_j], a.jobs, pipeline.LIMIT_FACTOR)
        for nm, s in fres.items():
            for t, j in enumerate(fill_j):
                fill[(j, nm)] = s[t]
        print(f"belsim: fill: {len(fill_j)} faults on {len(need)} unchanged configs ({time.time() - t1:.0f} s)",
              flush=True)
    # the new run
    names = [f"FF{c:02d}" for c in range(len(nsha))]
    bkept = set(cols)
    out_cols = [nm for nm in names if (nm in bkept and int(nm[2:]) not in chg) or nm in new]
    fd = out / "faultsim"
    fd.mkdir(parents=True, exist_ok=True)
    (out / "configs.json").write_text(Path(a.configs).read_text())
    incons = 0
    det_b = det_n = 0
    k = 0
    for name, size in sizes.items():
        with (fd / name).open("w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["id", "path", "polarity", *out_cols])
            for j in range(k, k + size):
                r = rows[j]
                bc = dict(zip(cols, r[3:]))
                cells = []
                for nm in out_cols:
                    if nm in new:
                        cells.append(new[nm][j])
                    else:
                        v = bc[nm]
                        f = fill.get((j, nm))
                        if f is not None:
                            if v != "-" and (v == "D") != (f == "D"):
                                incons += 1
                            v = f if v == "-" else v
                        cells.append(v)
                det_b += "D" in r[3:]
                det_n += "D" in cells
                w.writerow([*r[:3], *cells])
        k += size
    m = dict(meta)
    m["configs"] = hashlib.sha1((out / "configs.json").read_bytes()).hexdigest()
    if "cfg_shas" in m:
        m["cfg_shas"] = nsha
    m["belsim"] = {"base": str(base), "changed": changed, "left_out": sorted(left),
                   "fill_faults": len(fill_j), "fill_configs": len(need), "fill_inconsistent": incons,
                   "also": chk}
    if proof is not None:
        m["stim"] = now["stim"]
        m["belsim"]["stim_proof"] = {"file": str(Path(a.stim_proof).resolve()), "base_stim": meta["stim"],
                                     "old_rev": proof.get("old_rev"), "stimuli": proof.get("stimuli"),
                                     "faultsim": proof.get("faultsim")}
    (fd / "sample.json").write_text(json.dumps(m, indent=1))
    bk = json.loads((base / "faultsim" / "configs.json").read_text())
    (fd / "configs.json").write_text(json.dumps({"kept": out_cols, "left_out": sorted(
        set(bk.get("left_out", [])) - {f"FF{c:02d}" for c in chg} | set(left))}, indent=1))
    per = {nm: {"D": new[nm].count("D"),
                "base_D": sum(r[3 + cols.index(nm)] == "D" for r in rows) if nm in bkept else None}
           for nm in new}
    (fd / "belsim.json").write_text(json.dumps({"changed": changed, "left_out": left, "per_config": per,
                                                "detected_base": det_b, "detected_new": det_n,
                                                "fill_faults": len(fill_j), "fill_inconsistent": incons,
                                                "also": chk, "seconds": round(time.time() - t0)}, indent=1))
    print(f"belsim: {base.name} {det_b} -> {out.name} {det_n} of {n} detected "
          f"(fill inconsistent {incons}), {time.time() - t0:.0f} s -> {out}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
