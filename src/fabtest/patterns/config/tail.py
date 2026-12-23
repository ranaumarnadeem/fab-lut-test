"""fabtest tail: more configs in rounds, each fault-simulated with dropping before the next.

The run must have a drop-mode fault simulation (faultsim --drop, with cfg_shas). A new run
<run>_<mode><to> (or --name) starts as a copy of it; each round adds `round` configs:

  router  the router's own next configs (fab_router.build_config, as route_all: the same
          stall rule, 3 zero-gain configs end the router); the router state (open items,
          hist, the --opt reopen counts) is carried from round to round, the prior configs
          are graded once at the start, never again;
  pack    pack.pack on the sampled faults still undetected, with the same open items
          (updated in place by the new configs);
  auto    router first, then pack, then per round the mode whose last two rounds gained
          more sampled faults per config; a router that stalls leaves pack only.

The new configs are appended to configs.json (a pass entry with "tail": mode) and the fault
simulation appended to (pipeline.faultsim drop mode: only the new configs, on the faults
still undetected). --pick K: K candidate rounds with bias offsets 0, 1152, 2304, .. (whole
multiples keep the BlockRAM modes, cbits and letters of the index), each simulated on the
undetected sampled faults; the one detecting most is kept. That selects on the sample:
grade it on other faults (trackcmp --exclude-sample). A fill failure (SystemExit in the
router, e.g. loop repair) skips that candidate. Stop at --to configs, or after 3 rounds in a
row with fewer than 4 new sampled faults per 8 configs. run/tail.json logs every round.
"""
from __future__ import annotations

import copy
import csv
import json
import shutil
import time
from collections import defaultdict
from pathlib import Path

from fabtest import pipeline
from fabtest.util import atomic_write_text

PICK_STEP = 1152   # bias offset between --pick candidates (neutral replicates: multiples of 1152)


class State:
    """What the router and pack carry between rounds: graph, open items, hist, reopen counts."""

    def __init__(self, arr, prior: list, jobs: int):
        import multiprocessing as mp
        from fabtest.model import fabric
        from fabtest.patterns.config import fab_router as fr
        from fabtest.patterns.config import pack as pk
        t0 = time.time()
        self.arr = arr
        self.g = fr.Graph(arr)
        reach = self.g.reachable()
        self.open_work = {(t, o, k): fabric.work_items_m(fr.MM((t, o)), k) for t, o in self.g.ids
                          if (t, o) in reach for k in range(fr.MM((t, o)).fan_in) if not self.g.forbidden((t, o), k)}
        self.total = sum(len(v) for v in self.open_work.values())
        self.hist = defaultdict(int)
        self.seen = defaultdict(int)
        pk._JOB = (arr, prior)
        with mp.get_context("fork").Pool(jobs) as pool:
            for shown in pool.imap(pk._grade, range(len(prior))):
                for key, items in shown.items():
                    if key in self.open_work:
                        fr._take(self.open_work, key, items, self.seen)
        pk._JOB = None
        self.router_done = False
        print(f"  {len(prior)} prior configs graded once: {self.left()} of {self.total} router items open "
              f"({time.time() - t0:.0f} s)", flush=True)

    def left(self) -> int:
        return sum(len(v) for v in self.open_work.values())

    def copy(self) -> "State":
        n = copy.copy(self)
        n.open_work = {k: set(v) for k, v in self.open_work.items()}
        n.hist = defaultdict(int, self.hist)
        n.seen = defaultdict(int, self.seen)
        return n


def router_round(st: State, k: int, idx0: int) -> tuple[list, list]:
    """Up to k router configs from st (updated in place), as route_all's loop."""
    from fabtest.patterns.config import fab_router as fr
    arr, g, ow = st.arr, st.g, st.open_work
    new, log, stall = [], [], 0
    while len(new) < k and any(ow.values()):
        t0 = time.time()
        sels = fr.build_config(g, ow, st.hist, idx0 + len(new), lambda cfg, b: fr.backbone(cfg, b))
        shown = fr.grade_as_driven(arr, sels)
        for t, o in g.ids:
            kk = sels[t].get(o, 0) if arr.MT(t)[o].model != "direct" else 0
            key = (t, o, kk)
            if ow.get(key) and not (ow[key] & shown.get(key, set())):
                st.hist[(t, o)] += 1
        gained = sum(fr._take(ow, key, items, st.seen) for key, items in shown.items() if key in ow)
        left = st.left()
        print(f"  router config {idx0 + len(new)}: +{gained} items, {left} of {st.total} open "
              f"({time.time() - t0:.0f} s)", flush=True)
        if gained == 0:
            stall += 1
            if stall >= 3:
                st.router_done = True
                break
            continue
        stall = 0
        new.append({arr.tn(t): s for t, s in sels.items()})
        log.append({"gain": gained, "open": left, **({"backbone": g.last_seed} if getattr(g, "last_seed", None) else {}),
                    "tail": "router"})
    if not any(ow.values()):
        st.router_done = True
    return new, log


def _undetected(fdir: Path, faults: dict) -> list:
    out = []
    for p in sorted(fdir.glob("chunk_*.csv")):
        with p.open() as fh:
            r = csv.reader(fh)
            next(r)
            for row in r:
                if "D" not in row[3:]:
                    out.append(faults[row[0]])
    return out


def _count(nl, arr, data: dict, new: list, und: list, jobs: int) -> int:
    """Sampled undetected faults the configs new (after data's) detect (--pick)."""
    from fabtest.sim import stimuli as rf
    tmp = {**data, "configs": data["configs"] + new}
    n0 = len(data["configs"])
    stims = [rf.build_stim(arr, tmp, n0 + j) for j in range(len(new))]
    ffr, stat = pipeline._drop_group(nl, stims, und, jobs)
    ok = [s.name for s in stims if ffr[s.name] is None]
    if len(ok) < len(stims):
        return -1   # a config fails the fault-free check: not a candidate
    return sum(any(s[c] == "D" for c in ok) for s in stat)


def reverse_compact(spec, work: Path, run: Path, name: str | None = None, jobs: int = 2) -> Path:
    """Reverse-order compaction (fabtest compact --by reverse): the configs without a first
    detection in the run's drop-mode curve are left out (earlier configs detect all they
    detect), the others simulated last to first with fault dropping on the run's sample
    (each with its own index, so its own stimulus); a config with no first detection then is
    redundant too (every fault it detects is detected by a later one). Both steps keep the
    sample's detected set. The new run <run>_rc<k> keeps the others in their order,
    renumbered FF00.. (a "__n" marker keeps each config's stimulus: stimuli.numbered); its fault
    simulation is not carried over: run faultsim on it, on faults outside the sample the choice was
    made on (trackcmp --exclude-sample)."""
    from fabtest.sim import stimuli as rf
    from fabtest.sim.fastsim import fastsim
    t0 = time.time()
    fdir = run / "faultsim"
    meta = json.loads((fdir / "sample.json").read_text())
    data = json.loads((run / "configs.json").read_text())
    with (work / "synth" / "faults.csv").open() as fh:
        faults = list(csv.DictReader(fh))
    n = meta["n"]
    import random
    smp = sorted(random.Random(meta["seed"]).sample(range(len(faults)), n)) if n < len(faults) else list(range(n))
    nl = fastsim.Netlist("fabtest", work / "synth" / "netlist.json")
    arr = pipeline.model(spec)
    det = bytearray(n)
    first = {}
    left_out = []
    # forward: a config with no first detection in the run's own drop-mode curve detects only
    # faults that earlier configs detect: redundant, left out before the reverse pass
    fwd0 = set()
    if (fdir / "curve.json").exists() and meta.get("drop"):
        pipeline._up_to_date(work, run, "compact")
        fwd0 = {int(e["config"][2:]) for e in json.loads((fdir / "curve.json").read_text())["curve"] if e["new"] == 0}
    for c in reversed(range(len(data["configs"]))):
        if c in fwd0:
            continue
        todo = [j for j in range(n) if not det[j]]
        st = rf.build_stim(arr, data, c)
        ffr, stat = pipeline._drop_group(nl, [st], [faults[smp[j]] for j in todo], jobs)
        if ffr[st.name] is not None:
            left_out.append(st.name)
            continue
        new = 0
        for t, j in enumerate(todo):
            if stat[t][st.name] == "D":
                det[j] = 1
                new += 1
        first[c] = new
        print(f"  {st.name}: {new} first detected (reverse order), {100 * sum(det) / n:.2f}% "
              f"({time.time() - t0:.0f} s)", flush=True)
    keep = [c for c in range(len(data["configs"])) if first.get(c, 0) > 0]
    out = run.parent / (name or f"{run.name}_rc{len(keep)}")
    if out.resolve() == run.resolve() or (out.exists() and not (out / "rcompact.json").exists()):
        raise SystemExit(f"fabtest compact: {out} is the run or another run: choose another --to")
    out.mkdir(parents=True, exist_ok=True)
    new = {"configs": [data["configs"][c] if c == i else rf.numbered(arr, data["configs"][c], c) for i, c in enumerate(keep)],
           "log": [{"from": f"FF{c:02d}", **(data.get("log") or [{}] * len(data["configs"]))[c]} for c in keep],
           "chains": data.get("chains"), "compacted_from": str(run)}
    if data.get("passes"):   # the options of the run's last pass (pass_opts), as one pass
        new["passes"] = [{**data["passes"][-1], "configs": len(keep)}]
    atomic_write_text(out / "configs.json", json.dumps(new, indent=0))
    if (run / "work.json").exists():
        shutil.copy(run / "work.json", out / "work.json")
    atomic_write_text(out / "rcompact.json", json.dumps({
        "from": str(run), "sample": {k: meta[k] for k in ("seed", "n", "of")}, "configs": len(data["configs"]),
        "kept": [f"FF{c:02d}" for c in keep], "first_reverse": {f"FF{c:02d}": v for c, v in sorted(first.items())},
        "forward_zero": [f"FF{c:02d}" for c in sorted(fwd0)],
        "left_out": left_out, "detected": sum(det), "seconds": round(time.time() - t0)}, indent=0))
    print(f"fabtest compact: {len(fwd0)} configs without a first detection (forward), then reverse order: "
          f"{len(keep)} of {len(data['configs'])} configs kept ({sum(det)} of {n} sampled faults, "
          f"{time.time() - t0:.0f} s) -> {out}", flush=True)
    return out


@pipeline.pass_globals()
def tail(spec, work: Path, run: Path, to: int, rnd: int = 8, mode: str = "router", kinds=("mux", "carry", "ensr"),
         pick: int = 1, jobs: int = 2, name: str | None = None, solver: str = "greedy", time_limit: float = 120,
         weights: str | None = None, order: str = "weight", opts: dict | None = None,
         max_targets: int = 1000) -> Path:
    from fabtest.patterns.config import fab_router as fr
    from fabtest.patterns.config import pack as pk
    from fabtest.sim.fastsim import fastsim
    t_all = time.time()
    fdir = run / "faultsim"
    meta = json.loads((fdir / "sample.json").read_text()) if (fdir / "sample.json").exists() else {}
    if not meta.get("drop") or "cfg_shas" not in meta or not pipeline.faultsim_done(
            work, run, meta["n"], meta["seed"], meta["chunk"], drop=True, states=meta.get("states", 0)):
        raise SystemExit(f"fabtest tail: {run.name} needs a complete drop-mode fault simulation "
                         "(faultsim --drop) of its configs")
    out = run.parent / (name or f"{run.name}_{mode}{to}")
    how = {"mode": mode, "round": rnd, "pick": pick, "kinds": list(kinds), "solver": solver, "weights": weights,
           "order": order, "opts": dict(opts or {}), "source": {k: meta[k] for k in ("seed", "n", "cfg_shas")}}
    if out.resolve() == run.resolve():
        raise SystemExit("fabtest tail: --name is the run itself: choose another name")
    if out.exists():
        try:
            ours = json.loads((out / "tail.json").read_text()).get("from") == str(run)
        except (OSError, ValueError):
            ours = False
        if not ours:
            raise SystemExit(f"fabtest tail: {out} exists and is not a tail of {run.name}: choose another --name")
        tl = json.loads((out / "tail.json").read_text())
        other = [k for k, v in how.items() if k in tl and tl[k] != v]   # not written by an older fabtest: not compared
        if other:
            raise SystemExit(f"fabtest tail: {out.name} was made with another {', '.join(other)} (source: the configs or "
                             f"sample of {run.name}): choose another --name")
        print(f"fabtest tail: {out.name} resumed", flush=True)
    else:
        (out / "faultsim").mkdir(parents=True)
        for f in ("configs.json", "work.json"):
            if (run / f).exists():
                shutil.copy(run / f, out / f)
        for p in fdir.iterdir():
            if p.is_file() and (p.name.startswith("chunk_") or p.name in ("sample.json", "configs.json", "curve.json")):
                shutil.copy(p, out / "faultsim" / p.name)
        tl = {"from": str(run), **how, "rounds": []}
        atomic_write_text(out / "tail.json", json.dumps(tl, indent=0))
    ofd = out / "faultsim"
    m = json.loads((ofd / "sample.json").read_text())
    states = m.get("states", 0)
    if not pipeline.faultsim_done(work, out, m["n"], m["seed"], m["chunk"], drop=True, states=states):   # a round killed
        pipeline.faultsim(spec, work, out, m["n"], m["seed"], m["chunk"], jobs, drop=True, states=states)
    arr = pipeline.model(spec)
    pipeline.apply_caps(arr, spec)
    data = json.loads((out / "configs.json").read_text())
    po = pipeline.pass_opts(data)
    fr.CHAINS = po["chains"]
    if po["sr_pulse"] or po["mem_init"]:
        fr.SR_PULSE = 1
    if po["mem_init"]:
        fr.MEM_INIT = 1
    fr.OPTS = {**po["opts"], **(opts or {})}
    nl = fastsim.Netlist("fabtest", work / "synth" / "netlist.json")
    with (work / "synth" / "faults.csv").open() as fh:
        faults = {f["id"]: f for f in csv.DictReader(fh)}
    codes = pk.load_codes(arr, weights) if weights else None
    st = State(arr, data["configs"], jobs)
    gains = defaultdict(list)   # mode -> sampled faults per config of its rounds
    for r in tl["rounds"]:
        gains[r["mode"]].append(r["new"] / max(r["configs"], 1))
    low = 0
    while len(data["configs"]) < to:
        k = min(rnd, to - len(data["configs"]))
        if mode == "auto":
            mr = "router" if "router" not in gains and not st.router_done else "pack" if "pack" not in gains else \
                max(("router", "pack"), key=lambda x: sum(gains[x][-2:]) / len(gains[x][-2:]))
            if mr == "router" and st.router_done:
                mr = "pack"
        else:
            mr = mode
        if mr == "router" and st.router_done:
            print("fabtest tail: the router has stalled (3 configs without a new item): stop", flush=True)
            break
        t0 = time.time()
        und = _undetected(ofd, faults)
        n_prior = len(data["configs"])
        idx0 = n_prior + int(fr.opt("idx0"))
        cands = []
        for j in range(max(1, pick)):
            s2 = st.copy() if pick > 1 else st
            try:
                if mr == "router":
                    new, log = router_round(s2, k, idx0 + j * PICK_STEP)
                else:
                    new, log, info = pk.pack(arr, data["configs"], nl, und, k, time_limit, jobs, max_targets=max_targets,
                                             solver=solver, kinds=kinds, open_work=s2.open_work, codes=codes,
                                             order=order, bias0=idx0 + j * PICK_STEP)
                    for e in log:
                        e["tail"] = "pack"
            except SystemExit as e:   # a fill failure (loop repair): skip this candidate
                print(f"  candidate {j}: {e}: skipped", flush=True)
                continue
            if not new:
                continue
            got = _count(nl, arr, data, new, und, jobs) if pick > 1 else None
            if pick > 1:
                print(f"  candidate {j} (bias offset {j * PICK_STEP}): {len(new)} configs, {got} sampled faults",
                      flush=True)
            cands.append((got if got is not None else 0, j, new, log, s2))
        if not cands:
            if mr == "router" and mode == "auto":
                st.router_done = True
                continue
            print(f"fabtest tail: no {mr} config could be made: stop", flush=True)
            break
        got, j, new, log, st = max(cands, key=lambda c: (c[0], -c[1]))
        passes = data.get("passes") or [{"configs": n_prior, "chains": data.get("chains")}]
        data = {**data, "configs": data["configs"] + new, "log": (data.get("log") or []) + log,
                "items": {"total": st.total, "shown": st.total - st.left()},
                "passes": passes + [{"configs": len(new), "chains": fr.CHAINS, "tail": mr,
                                     **({"sr_pulse": 1} if fr.SR_PULSE else {}),
                                     **({"mem_init": 1} if fr.MEM_INIT else {}),
                                     **({"opts": dict(fr.OPTS)} if fr.OPTS else {}),
                                     **({"pick": j} if pick > 1 else {})}]}
        atomic_write_text(out / "configs.json", json.dumps(data, indent=0))
        pipeline.faultsim(spec, work, out, m["n"], m["seed"], m["chunk"], jobs, drop=True, ff=arr, nl=nl, states=states)
        cv = json.loads((ofd / "curve.json").read_text())
        names = {f"FF{c:02d}" for c in range(n_prior, len(data["configs"]))}
        newd = sum(e["new"] for e in cv["curve"] if e["config"] in names)
        left_out = [c for c in cv["left_out"] if c in names]
        cov = cv["curve"][-1]["coverage"]
        rec = {"mode": mr, "configs": len(new), "first": n_prior, "new": newd, "coverage": cov, "pick": j,
               "left_out": left_out, "items_open": st.left(), "seconds": round(time.time() - t0)}
        tl["rounds"].append(rec)
        atomic_write_text(out / "tail.json", json.dumps(tl, indent=0))
        gains[mr].append(newd / max(len(new), 1))
        print(f"fabtest tail: round {len(tl['rounds'])} ({mr}): configs {n_prior}..{len(data['configs']) - 1}, "
              f"+{newd} sampled faults, {cov:.2f}%" + (f", left out {', '.join(left_out)}" if left_out else "")
              + f" ({time.time() - t0:.0f} s)", flush=True)
        low = low + 1 if newd * 8 < 4 * max(len(new), 1) else 0
        if low >= 3:
            print("fabtest tail: 3 rounds with fewer than 4 new sampled faults per 8 configs: stop", flush=True)
            break
    print(f"fabtest tail: {len(data['configs'])} configs ({time.time() - t_all:.0f} s) -> {out}", flush=True)
    return out
