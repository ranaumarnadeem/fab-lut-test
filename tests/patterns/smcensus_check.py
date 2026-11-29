#!/usr/bin/env python3
"""scripts/smcensus.py on a small fabric with RegFile, DSP and BlockRAM (F4, a stored run).

  python3 tests/patterns/smcensus_check.py [--work build/fabtest/F4-<hash>] [--run su_f4b2]
                                           [--faults 200] [--configs 6] [--jobs 2]

Checks:
  1. netlist structure: every model mux with select bits is found in the gate netlist, every
     constant leg is the model's constant, every leg whose source is a mux is that mux's
     output net;
  2. name mapping: every named net that names a BEL-input mux (an internal net of
     inst_cus_mux.._<mux>, <mux>_input[k], the BEL pin, the tile net, the RAM side of a pass
     BEL) lies at that mux structurally, and every BEL-input mux with select bits is hit by at
     least one such name;
  3. the census of the run's first --faults undetected switch-matrix faults over the first
     --configs configs: one class per fault, the classes sum to the fault count (in total and
     per part), every per-config string has one entry per config, no missed fault differs at
     a pad, the gates agree with the model at the mux output nets of config 0.
SKIP (77) when no F4 work dir with a netlist or no stored run is there. Scratch output in
build/tests/smcensus/.
"""
from __future__ import annotations

import importlib.util
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from common import BUILD, RESULTS, ROOT, SKIP, TEST_RUNS  # noqa: E402


def load_script():
    spec = importlib.util.spec_from_file_location("smcensus", ROOT / "scripts" / "smcensus.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["smcensus"] = mod   # the worker pool pickles its functions by module name
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    args = sys.argv[1:]

    def arg(name, default):
        return args[args.index(name) + 1] if name in args else default
    work = arg("--work", None)
    if work is None:
        cands = sorted(p for p in (BUILD / "fabtest").glob("F4-*") if (p / "synth" / "netlist.json").exists())
        if not cands:
            print("smcensus_check: SKIP (no F4 work dir with a netlist under build/fabtest)")
            return SKIP
        work = cands[-1]
    work = Path(work)
    run = RESULTS / work.name / arg("--run", "su_f4b2")
    if not (run / "configs.json").exists() or not list((run / "faultsim").glob("chunk_*.csv")):
        print(f"smcensus_check: SKIP (no stored run with a fault simulation at {run})")
        return SKIP
    n_faults, n_cfg, jobs = int(arg("--faults", 200)), int(arg("--configs", 6)), int(arg("--jobs", 2))
    sm = load_script()
    bad = []

    # 1. structure
    spec, ff, g, nl, data = sm.load_run(work, run)
    S = sm.Struct(nl, ff, g)
    bit_of, st = sm.canon_bits(S, g)
    n_real = sum(1 for t in ff.tiles for m in ff.MT(t).values() if m.model != "direct" and m.sel)
    if len(S.out) != n_real or S.fail:
        bad.append(f"structure: {len(S.out)} of {n_real} muxes found, {len(S.fail)} failed: {list(S.fail.items())[:3]}")
    for k in ("const differs", "leg unresolved", "leg differs from source mux output", "source net: legs disagree"):
        if st[k]:
            bad.append(f"structure: {k}: {st[k]}")
    print(f"smcensus_check: {len(S.out)} of {n_real} muxes in the netlist, cross-check {dict(st)}")

    # 2. names of the BEL-input muxes
    want = {(t, o) for t in ff.tiles for o, m in ff.MT(t).items()
            if m.sink == "bel_input" and m.model != "direct" and m.sel and ff.types[t] not in ("LUT4AB", "W_IO")}
    hit, wrong, how = Counter(), [], Counter()
    for name, b in nl.net_bit.items():
        nm = sm.name_mux(ff, name)
        if nm is None or (nm[0], nm[1]) not in want:
            continue
        i = (nm[0], nm[1])
        loc = S.locate(int(b))
        ok = loc["mux"] == i or (nm[2] == "input" and any(a == i for a, _k in S.leg_readers.get(int(b), ())))
        if ok:
            hit[i] += 1
            how[nm[2]] += 1
        else:
            wrong.append((name, nm, loc))
    miss = sorted(want - set(hit))
    if miss:
        bad.append(f"names: {len(miss)} of {len(want)} BEL-input muxes have no named net, e.g. {miss[:3]}")
    if wrong:
        bad.append(f"names: {len(wrong)} named nets lie at another mux, e.g. {wrong[:2]}")
    print(f"smcensus_check: {len(want)} BEL-input muxes, {sum(hit.values())} named nets at them {dict(how)}, "
          f"{len(wrong)} elsewhere")

    # 3. the census
    out = TEST_RUNS / "smcensus"
    res = sm.census(work, run, out, None, [], jobs, n_cfg, n_faults, reuse=False)
    F, T = res["faults"], res["tables"]
    nc = res["meta"]["configs"]
    if not F:
        bad.append("census: no undetected switch-matrix fault found")
    cls = Counter(f["class"] for f in F)
    if set(cls) - set(sm.CLASSES) or sum(cls.values()) != len(F) or T["sum"] != len(F):
        bad.append(f"census: classes {dict(cls)} do not sum to {len(F)} faults")
    if any(T["classes"][c] != cls[c] for c in sm.CLASSES):
        bad.append(f"census: class table {T['classes']} differs from the faults {dict(cls)}")
    per_part = Counter(f["part"] for f in F)
    for p, v in T["class_by_part"].items():
        if sum(v.values()) != per_part[p]:
            bad.append(f"census: part {p}: classes sum to {sum(v.values())}, {per_part[p]} faults")
    if sum(sum(v.values()) for v in T["class_by_part_family"].values()) != len(F):
        bad.append("census: the part / family table does not sum to the fault count")
    if sum(sum(v.values()) for v in T["furthest_stage_by_part"].values()) != len(F):
        bad.append("census: the stage table does not sum to the fault count")
    for f in F:
        for k in ("sel", "act", "own", "pin", "mem", "bo", "pad", "obs_router", "obs_bel", "item", "stage"):
            if len(f[k]) != nc:
                bad.append(f"census: fault {f['id']}: {k} has {len(f[k])} entries for {nc} configs")
                break
        if "D" in f["pad"]:
            bad.append(f"census: missed fault {f['id']} differs at a pad ({f['pad']})")
    for c, v in res["netlist"]["gates_vs_model"].items():
        if v["muxes_differing"]:
            bad.append(f"census: {c}: {v['muxes_differing']} mux output nets differ from the model ({v['examples'][:3]})")
    if not res["netlist"]["gates_vs_model"]:
        bad.append("census: the gates-against-model check of the mux outputs did not run")
    print(f"smcensus_check: {len(F)} faults over {nc} configs, classes {T['classes']}, parts {dict(per_part)}")
    for b in bad:
        print("  FAIL:", b)
    print("smcensus_check:", "FAIL" if bad else "PASS")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
