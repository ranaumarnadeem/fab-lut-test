"""fabtest gaps: why the undetected faults of a run are missed (a fault dictionary).

Per undetected fault of the run's fault simulation (any D counts as detected; drop mode
works), one CNF on its tile window (untestable.Checker) and many solves under assumptions
on it:

  1. the free check: U (proven untestable) or C (not decided) end it;
  2. its nearest switch-matrix muxes (pack.nearest_muxes): none, the fault is outside the
     mux trees (LUT, flop, carry, memory or IO logic);
  3. per mux, one solve per assignment of its select latches, the other nearest muxes on a
     constant input (when their code map is known; else free), the rest of the window free:
     the select codes that show the fault through that mux (the dictionary); with several
     nearest muxes and a config whose selects cannot show it (step 4), again with the other
     muxes as that config loads them (a second CNF), which keeps the fault off them;
  4. per loaded config, one solve with the select latches of every nearest mux as the
     config loads them (kernel dump at the end of its stimulus), the rest free: does it
     select a code that can show the fault; the router model (fab_router.grade_as_driven)
     says whether that config shows any item at a nearest mux, i.e. its output is observed
     with a toggling input; and one solve with every config latch of the window fixed to
     that config: can the config show the fault in the tile at all.

Classes (the first that applies):
  untestable        free check UNSAT (proof)
  undecided         free check over the conflict budget, or every deciding solve over it
  outside mux trees no switch-matrix mux in the fault's first forward level
  code never used   no loaded config selects a code that can show it
  not observed      a config selects a showing code, none of those observes the mux output
  masked in the tile  selected and observed, but with every latch of the tile as that config
                    loads it the fault cannot show in the tile: another setting hides it
                    (reconvergence, a LUT table, a register mode, or a faulty config bit
                    that holds the value the config loads); split by _masked_why into the
                    fault site being a config latch, the other muxes' select latches, the
                    other latches (LUT tables, mode bits), either group or both groups
  vector / X       selected, observed and locally testable in some config: the vectors,
                    the timing (chain depth, the pulse) or X keep it undetected

Select latches of a mux: the config latches of its tile whose forward cone (combinational
cells of the tile instance, stopping at switch-matrix outputs) reaches that mux only, the
ceil(log2 fan_in) closest to it. Their bit order and polarity are inferred from the loaded
configs' codes and dumped values (a latch whose value is bit i of the code, or its
complement, in every config); a mux where that fails keeps its codes as seen in the configs
only. run/gaps.json: classes, per part, and per fault the showing codes (pack --weights
dict reads them), keyed by the configs and the netlist.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import multiprocessing as mp
import time
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

LATCH, DFF = 4, 5
MAX_DEPTH = 16   # gate levels from a select latch to its mux output
CLASSES = ("untestable", "undecided", "outside mux trees", "code never used", "not observed",
           "masked in the tile", "vector / X")
MASKED = ("own latch", "other mux selects", "LUT / mode latches", "either group", "both groups", "undecided")
_LATCHES: frozenset = frozenset()   # config latch outputs (set by gaps(), read by the workers)
_SEL_NETS: frozenset = frozenset()   # the select latches of every mux


def select_latches(nl, mux_of: dict) -> dict:
    """mux bit -> [(latch net, depth)] of its select latches (module docstring)."""
    from fabtest.patterns.config import fab_router as fr
    inst = [n.split(".", 1)[0] for n in nl.cell_names]
    own = defaultdict(list)
    for k, c in enumerate(nl.store):
        if not nl.store_is_latch[k]:
            continue
        b = int(nl.out[c])
        i0 = inst[c]
        hit: dict = {}
        front, seen = [b], {b}
        for d in range(MAX_DEPTH):
            nxt = []
            for n in front:
                for r in nl.rd_idx[nl.rd_off[n]:nl.rd_off[n + 1]]:
                    r = int(r)
                    if nl.type[r] >= LATCH or inst[r] != i0:
                        continue
                    o = int(nl.out[r])
                    if o in mux_of:
                        hit.setdefault(o, d + 1)
                        continue
                    if o not in seen:
                        seen.add(o)
                        nxt.append(o)
            front = nxt
            if len(hit) > 1 or not front:
                break
        if len(hit) == 1:
            m, d = next(iter(hit.items()))
            own[m].append((b, d))
    out = {}
    for m, ls in own.items():
        t, o = mux_of[m]
        mt = fr.MM((t, o))
        want = math.ceil(math.log2(mt.fan_in)) if mt.fan_in > 1 and mt.model != "direct" else 0
        out[m] = sorted(sorted(ls, key=lambda x: (x[1], x[0]))[:want])
    return out


def dump_latches(nl, st, latch_nets: np.ndarray) -> np.ndarray:
    """Values (0 / 1 / 2 = X) of latch_nets at the end of stimulus st (kernel dump)."""
    from fabtest.sim.fastsim import fastsim
    eng = fastsim.Engine(nl, [st], W=1, limit_factor=200)
    h = np.zeros(nl.n_nets, dtype=np.uint64)
    lo = np.zeros(nl.n_nets, dtype=np.uint64)
    eng.lib.set_dump(fastsim._p(h), fastsim._p(lo))
    try:
        eng.run_one([], 0)
    finally:
        eng.lib.set_dump(None, None)
    h1, l1 = (h & np.uint64(1)).astype(np.int8), (lo & np.uint64(1)).astype(np.int8)
    v = np.where(h1 & l1, 2, np.where(h1, 1, 0)).astype(np.int8)
    return v[latch_nets]


def code_map(codes: list[int], vals: list[tuple], n_bits: int, fan_in: int) -> dict | None:
    """Select-latch values -> code for every code < fan_in, when each latch is bit i of the
    code (or its complement) in every config (codes / vals: per config); None otherwise."""
    if not n_bits:
        return {(): 0}
    pick = []
    for j in range(n_bits):
        cand = [(i, inv) for i in range(n_bits) for inv in (0, 1)
                if all(v[j] == ((k >> i) & 1) ^ inv for k, v in zip(codes, vals))]
        if len(cand) != 1:
            return None
        pick.append(cand[0])
    if len({i for i, _ in pick}) != n_bits:
        return None
    out = {}
    for k in range(fan_in):
        out[tuple(((k >> i) & 1) ^ inv for i, inv in pick)] = k
    return out


_G = None   # (checker, per-config fix arrays, the select data) for the forked workers


class _Fix:
    """A fix array of the free nets: the given nets fixed, every other net free (2)."""

    def __init__(self, nets, vals):
        self.d = dict(zip(nets, vals))

    def __getitem__(self, idx):
        return np.array([self.d.get(int(i), 2) for i in idx], dtype=np.int8)


def _one(item):
    """Classify one fault (worker)."""
    fid, bit, pol, near = item
    ck, cfix, sel, cfg_tuple, cfg_obs, neutral = _G
    nc = len(cfix)
    # (a) per mux and select assignment, the other nearest muxes on a constant input (neutral,
    # when known): the codes that show the fault through that mux (the dictionary);
    # (b) per config, the select latches of every nearest mux as it loads them, the rest of
    # the tile free: does it select a showing code; (c) per config, every latch as it loads.
    fixes, owner = [], []
    for m in near:
        ls = [b for b, _ in sel.get(m, ())]
        on, ov = [], []
        for m2 in near:
            if m2 != m and neutral.get(m2) is not None:
                on += [b for b, _ in sel[m2]]
                ov += list(neutral[m2])
        for a in range(1 << len(ls)):
            fixes.append(_Fix(ls + on, [(a >> j) & 1 for j in range(len(ls))] + ov))
            owner.append((m, tuple((a >> j) & 1 for j in range(len(ls)))))
    n_sel = len(fixes)
    for c in range(nc if near else 0):
        ns, vs = [], []
        for m in near:
            ns += [b for b, _ in sel.get(m, ())]
            vs += list(cfg_tuple[c].get(m, ()))
        fixes.append(_Fix(ns, vs))
    nb = len(fixes)   # (c) from here
    st = ck.check(bit, pol, fixes=fixes + cfix)   # one CNF: the free solve, then under assumptions
    if st == "U":
        return fid, {"class": "untestable", "why": ck.why}
    if st == "C":
        return fid, {"class": "undecided"}
    hits, und = set(ck.hits), set(ck.undecided)
    local = {k - nb for k in hits if k >= nb}
    if not near:
        return fid, {"class": "outside mux trees", "local": sorted(local)}
    show = defaultdict(set)
    for k in hits:
        if k < n_sel:
            show[owner[k][0]].add(owner[k][1])
    sel_c = sorted(k - n_sel for k in hits if n_sel <= k < nb)
    miss = [c for c in range(nc) if c not in set(sel_c)]
    if len(near) > 1 and miss:   # (a) again, the other muxes as a config loads them that cannot show it
        c0 = miss[0]
        fixes, owner = [], []
        for m in near:
            ls = [b for b, _ in sel.get(m, ())]
            on = [b for m2 in near if m2 != m for b, _ in sel.get(m2, ())]
            ov = [v for m2 in near if m2 != m for v in cfg_tuple[c0].get(m2, ())]
            for a in range(1 << len(ls)):
                fixes.append(_Fix(ls + on, [(a >> j) & 1 for j in range(len(ls))] + ov))
                owner.append((m, tuple((a >> j) & 1 for j in range(len(ls)))))
        if ck.check(bit, pol, fixes=fixes) == "T":
            show = defaultdict(set)
            for k in ck.hits:
                show[owner[k][0]].add(owner[k][1])
    rec = {"mux": [[m, sorted(show[m])] for m in near], "local": sorted(local)}
    obs_c = [c for c in sel_c if any(m in cfg_obs[c] for m in near)]
    rec["sel"], rec["obs"] = sel_c, obs_c
    if not sel_c:
        rec["class"] = "undecided" if any(n_sel <= k < n_sel + nc for k in und) else "code never used"
    elif not obs_c:
        rec["class"] = "not observed"
    elif any(c in local for c in obs_c):
        rec["class"] = "vector / X"
    elif any(c + nb in und for c in obs_c):
        rec["class"] = "undecided"
    else:
        rec["class"] = "masked in the tile"
        rec["masked"] = _masked_why(ck, bit, pol, near, sel, cfix[obs_c[0]])
    return fid, rec


def _masked_why(ck, bit, pol, near, sel, fx0) -> str:
    """Which latches of the first observing config (fx0: its latch values) mask a fault
    (MASKED): the fault site is a config latch itself; else two solves, (1) the select
    latches of the other switch-matrix muxes free, every other latch as loaded, (2) every
    select latch as loaded, the other latches (LUT tables, mode bits) free: the fault shows
    in the tile with (1) only, (2) only, either, or neither (both groups must change)."""
    if bit in _LATCHES:
        return MASKED[0]
    own = {b for m in near for b, _ in sel.get(m, ())}
    others = np.array(sorted(_SEL_NETS - own), dtype=np.int64)
    f1 = fx0.copy()
    if len(others):
        f1[others] = 2
    sn = np.array(sorted(_SEL_NETS), dtype=np.int64)
    f2 = np.full(len(fx0), 2, dtype=np.int8)
    f2[sn] = fx0[sn]
    if ck.check(bit, pol, fixes=[f1, f2]) != "T":
        return MASKED[5]
    h, u = set(ck.hits), set(ck.undecided)
    if h == {0}:
        return MASKED[1]
    if h == {1}:
        return MASKED[2]
    if h:
        return MASKED[3]
    return MASKED[5] if u else MASKED[4]


def _grade(c):
    from fabtest.patterns.config import fab_router as fr
    arr, data = _G
    sels = {t: dict(data["configs"][c][arr.tn(t)]) for t in arr.tiles}
    return c, {(t, o) for (t, o, _k), v in fr.grade_as_driven(arr, sels).items() if v}


def gaps(spec, work: Path, run: Path, jobs: int = 2, limit: int | None = None) -> str:
    """The fault dictionary and the miss classes of a run (module docstring): run/gaps.json,
    and the class table (returned). limit: only the first N undetected faults (a smoke)."""
    global _G
    from fabtest import pipeline, synth
    from fabtest.patterns.config import fab_router as fr
    from fabtest.patterns.config import pack as pk
    from fabtest.sim import untestable as ut
    from fabtest.sim.fastsim import fastsim
    t0 = time.time()
    fdir = run / "faultsim"
    rows = pipeline._rows(fdir)
    if not rows:
        raise SystemExit("fabtest gaps: no fault simulation results (run faultsim first)")
    pipeline._same_netlist(work, fdir, "gaps")
    cols = [c for c in rows[0] if c not in ("id", "path", "polarity")]
    und = [r for r in rows if not any(r[c] == "D" for c in cols)]
    if limit:
        und = und[:limit]
    nets = {r["id"]: None for r in und}
    with (work / "synth" / "faults.csv").open() as fh:
        for f in csv.DictReader(fh):
            if f["id"] in nets:
                nets[f["id"]] = f["net"]
    data = json.loads((run / "configs.json").read_text())
    kept = json.loads((fdir / "configs.json").read_text())["kept"]
    idx = [int(n[2:]) for n in kept]
    nl = fastsim.Netlist("fabtest", work / "synth" / "netlist.json")
    arr = pipeline.model(spec)
    pipeline.apply_caps(arr, spec)
    fr.Graph(arr)   # fr.MM (mux models) of this array
    mux_of = pk.mux_nets(nl)
    sel = select_latches(nl, mux_of)
    mid = {m: mux_of[m] for m in mux_of}   # bit -> (tile, mux)
    # per config: its select-latch values per mux, and every latch value (the per-config fixes)
    from fabtest.sim import stimuli as rf
    latch = np.array(sorted(int(nl.out[c]) for k, c in enumerate(nl.store) if nl.store_is_latch[k]), dtype=np.int64)
    sel_nets = sorted({b for ls in sel.values() for b, _ in ls})
    pos = {int(b): j for j, b in enumerate(latch)}
    cfix, cfg_tuple = [], []
    for c in idx:
        st = rf.build_stim(arr, data, c)
        v = dump_latches(nl, st, latch)
        fx = np.full(nl.n_nets, 2, dtype=np.int8)
        fx[latch] = v
        cfix.append(fx)
        cfg_tuple.append({m: tuple(int(v[pos[b]]) for b, _ in ls) for m, ls in sel.items()})
    # code maps per mux from the configs' codes
    maps, n_map = {}, Counter()
    for m, ls in sel.items():
        t, o = mid[m]
        mt = fr.MM((t, o))
        codes = [data["configs"][c][arr.tn(t)].get(o, 0) for c in idx]
        vals = [cfg_tuple[j][m] for j in range(len(idx))]
        cm = code_map(codes, vals, len(ls), mt.fan_in)
        if cm is None:
            cm = {v: k for k, v in zip(codes, vals)}
            n_map["from configs only"] += 1
        else:
            n_map["inferred"] += 1
        maps[m] = cm
    neutral = {}   # mux -> select values of a constant input (it passes no fault), when known
    for m, cm in maps.items():
        mt = fr.MM(mid[m])
        inv_cm = {k: v for v, k in cm.items()}
        k0 = next((k for k in range(mt.fan_in) if mt.inputs[k].kind == "const" and k in inv_cm), None)
        if k0 is not None:
            neutral[m] = inv_cm[k0]
    print(f"fabtest gaps: {len(und)} undetected faults of {len(rows)}, {len(idx)} configs; "
          f"{len(sel)} muxes with select latches ({n_map['inferred']} code maps inferred, "
          f"{n_map['from configs only']} from the configs only, {len(neutral)} with a constant input); "
          f"{len(sel_nets)} select latches ({time.time() - t0:.0f} s)", flush=True)
    # observed per config: the muxes at which the router model shows an item
    _G = (arr, data)
    with mp.get_context("fork").Pool(jobs) as pool:
        got = dict(pool.imap_unordered(_grade, idx))
    cfg_obs = []
    bit_of = {v: k for k, v in mid.items()}
    for c in idx:
        cfg_obs.append({bit_of[i] for i in got[c] if i in bit_of})
    print(f"  {len(idx)} configs graded ({time.time() - t0:.0f} s)", flush=True)
    ck = ut.Checker(nl)
    items = []
    for r in und:
        b = int(nl.net_bit[nets[r["id"]]])
        near = sorted(bit_of[mm] for mm in pk.nearest_muxes(nl, mux_of, b) if mm in bit_of)
        items.append((r["id"], b, int(r["polarity"]), near))
    global _LATCHES, _SEL_NETS
    _G = (ck, cfix, sel, cfg_tuple, cfg_obs, neutral)
    _LATCHES, _SEL_NETS = frozenset(int(b) for b in latch), frozenset(int(b) for b in sel_nets)
    with mp.get_context("fork").Pool(jobs) as pool:
        res = dict(pool.imap_unordered(_one, items, chunksize=16))
    _G = None
    part = {r["id"]: pipeline.part_of(spec, r["path"]) for r in und}
    cls = Counter(v["class"] for v in res.values())
    msk = Counter(v["masked"] for v in res.values() if "masked" in v)
    by_part = defaultdict(Counter)
    for fid, v in res.items():
        by_part[part[fid]][v["class"]] += 1
    out = {}
    for fid, v in res.items():
        e = {"class": v["class"], "part": part[fid]}
        if "masked" in v:
            e["masked"] = v["masked"]
        if "mux" in v:
            e["codes"] = []
            for m, ts in v["mux"]:
                t, o = mid[m]
                ks = sorted({maps[m].get(tuple(x), -1) for x in ts})
                e["codes"].append([arr.tn(t), o, ks])
            e["sel"] = [kept[j] for j in v["sel"]]
            e["obs"] = [kept[j] for j in v["obs"]]
        if "local" in v:
            e["local"] = [kept[j] for j in v["local"]]
        out[fid] = e
    meta = {"configs": hashlib.sha1((run / "configs.json").read_bytes()).hexdigest(),
            "netlist": synth.netlist_key(work), "faults_sampled": len(rows), "undetected": len(und),
            "kept": kept, "classes": dict(cls), "masked": dict(msk), "by_part": {k: dict(v) for k, v in by_part.items()},
            "maps": dict(n_map), "seconds": round(time.time() - t0)}
    from fabtest.util import atomic_write_text
    atomic_write_text(run / "gaps.json", json.dumps({**meta, "faults": out}, indent=0))
    L = [f"fabtest gaps: {len(und)} undetected of {len(rows)} sampled faults, {len(idx)} configs "
         f"({time.time() - t0:.0f} s) -> {run / 'gaps.json'}"]
    for k in CLASSES:
        if cls[k]:
            L.append(f"  {k:20s} {cls[k]:6d}  " + ", ".join(f"{p} {n[k]}" for p, n in sorted(by_part.items(),
                                                                                         key=lambda x: -x[1][k]) if n[k]))
    if msk:
        L.append("  masked in the tile by: " + ", ".join(f"{k} {msk[k]}" for k in MASKED if msk[k]))
    no_local = sum(1 for v in res.values() if v["class"] == "outside mux trees" and not v.get("local"))
    L.append(f"  outside mux trees with no config that can show it in its tile: {no_local} of {cls['outside mux trees']}")
    return "\n".join(L) + "\n"
