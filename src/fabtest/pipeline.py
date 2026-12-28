"""fabtest run / route / faultsim / report (fabtest P5).

The fabric's work dir (build/fabtest/<fabric>, fabtest/project.py) holds the intermediates
(project copy, spec, netlist, fault list). Every run gets its own directory,
results/<fabric>/<run>/:
  configs.json              the test configs: routed (route, checkpointed after every
                            config; --extend adds configs) or copied (--configs-from)
  work.json                 the work dir the run belongs to
  faultsim/sample.json      the fault sample (seed, size) and what it was simulated from
                            (configs, netlist, kernel, vectors, stimulus code)
  faultsim/chunk_<i>.csv    per sampled fault: status per config (D detected, P possibly,
                            T / U not; - not simulated: drop mode, faultsim --drop); a
                            chunk that exists is not run again
  faultsim/curve.json       drop mode: coverage after each config (first detections)
  faultsim/configs.json     configs that pass the fault-free check, and those left out
  faultsim/stale/<time>/    a fault simulation set aside: its netlist, configs or kernel
                            changed, or (--force) another sample was asked for
  report.txt                coverage, all configs and per tile type, 95% interval
  powerup.json              power-up check of a sample of the X-only faults (powerup)
  export/                   the test program (fabtest/export)
Nothing a step made is deleted without --force: results that no longer match their
inputs are moved aside, and a run that holds other configs or another sample is refused.
"""
from __future__ import annotations

import contextlib
import csv
import hashlib
import json
import os
import random
import re
import shutil
import time
from collections import Counter, defaultdict
from pathlib import Path

from fabtest.settings import Fail
from fabtest.util import atomic_open, atomic_write_json, atomic_write_text, only_one, pm95

LIMIT_FACTOR = 200   # kernel steps per cell before a lane counts as a timeout (T)


def _runs(base: Path) -> list[str]:
    return sorted(p.name for p in base.glob("*") if (p / "configs.json").exists())


def run_dir(work: Path, name: str | None, create: bool = False) -> Path:
    """results/<fabric>/<name>; without a name a new one (create: timestamp) or the latest
    (the run whose configs changed last). A named run that does not exist is an error
    unless create."""
    from fabtest.paths import RESULTS
    base = RESULTS / work.name
    if name:
        d = base / name
        if not create and not d.exists():
            raise Fail(f"fabtest: no run {name} in {base} (runs: {', '.join(_runs(base)) or 'none'})", 3)
    elif create:
        d = base / time.strftime("%Y%m%d-%H%M%S")
    else:
        runs = sorted((p for p in base.glob("*") if (p / "configs.json").exists()),
                      key=lambda p: (p / "configs.json").stat().st_mtime)
        if not runs:
            raise Fail(f"fabtest: no run in {base} (fabtest route, or --run NAME --from JSON)", 3)
        d = runs[-1]
    d.mkdir(parents=True, exist_ok=True)
    if not (d / "work.json").exists():
        atomic_write_json(d / "work.json", {"work": str(Path(work).resolve())})
    return d


def _rows(fdir: Path) -> list[dict]:
    """Every row of a run's fault simulation chunks (all of them with the same configs)."""
    rows, head = [], None
    for p in sorted(fdir.glob("chunk_*.csv")):
        with p.open() as fh:
            r = csv.DictReader(fh)
            if head is None:
                head = r.fieldnames
            elif r.fieldnames != head:
                raise SystemExit(f"fabtest: {p} has other configs than the run's first chunk: "
                                 "run faultsim again (--force)")
            rows += list(r)
    return rows


def use_configs(run: Path, configs_from: Path | None) -> Path:
    """The run's configs.json; --configs-from copies a stored config set into the run."""
    dst = run / "configs.json"
    if configs_from is not None:
        if dst.exists() and dst.read_bytes() != Path(configs_from).read_bytes():
            raise SystemExit(f"fabtest: {dst} holds other configs (use a new --run)")
        atomic_write_text(dst, Path(configs_from).read_text())   # never a half-written copy (1.7)
    if not dst.exists():
        raise SystemExit(f"fabtest: {dst} missing (fabtest route, or --configs-from JSON)")
    return dst


def model(spec):
    from fabtest.model.generic import GenericFabric
    return GenericFabric(spec)


def apply_caps(ff, spec) -> None:
    """The route caps of the fabric's settings (fabtest.toml [route]) on the model and router."""
    from fabtest import config
    from fabtest.patterns.config import fab_router as fr
    c = spec.cfg["route"]
    ff.route_max_pop, ff.route_max_reach, ff.loop_max_moves = c["max_pop"], c["max_reach"], c["loop_max_moves"]
    fr.BRAM_MAX_POP, fr.CONST_RADIUS, fr.BACK_MAX_POP = c["bram_max_pop"], c["const_radius"], c["back_max_pop"]
    f = max(1.0, len(ff.tiles) / config.DEMO_TILES)
    fr.FILL_TRIES, fr.FILL_ROTATE = int(20000 * f), int(5000 * f)


def pass_opts(data: dict) -> dict:
    """The options of a config set's last pass (configs.json "passes"): sr_pulse and mem_init
    (0 / 1), chains, opts (route / pack --opt). A set without passes (compact, older fabtest):
    its chains, and sr_pulse / mem_init when a config carries their markers (__rst / __ini)."""
    ps = data.get("passes")
    if ps:
        p = ps[-1]
        return {"sr_pulse": int(bool(p.get("sr_pulse"))), "mem_init": int(bool(p.get("mem_init"))),
                "chains": p.get("chains") or data.get("chains") or 2, "opts": dict(p.get("opts") or {})}
    marks = {k for c in data.get("configs", ()) for s in c.values() for k in s if k in ("__rst", "__ini")}
    return {"sr_pulse": int("__rst" in marks), "mem_init": int("__ini" in marks),
            "chains": data.get("chains") or 2, "opts": {}}


def _config_set_text(configs: list, rest: dict, texts: dict) -> str:
    """json.dumps({"configs": configs, **rest}, indent=0), the text of each config made once and
    kept in texts: a config is not changed once it is chosen (route_all), and indent=0 text is
    the same at any depth. rest is not empty."""
    parts = []
    for c in configs:
        hit = texts.get(id(c))
        if hit is None:
            hit = texts[id(c)] = (c, json.dumps(c, indent=0))
        parts.append(hit[1])
    body = "[\n" + ",\n".join(parts) + "\n]" if parts else "[]"
    return '{\n"configs": ' + body + ",\n" + json.dumps(rest, indent=0)[2:]


STATE = "route_state.json"   # next to configs.json: route_all's search state after its configs


def _route_state(run: Path) -> dict | None:
    """run/route_state.json when it belongs to run/configs.json as it is (written with it at
    every checkpoint), else None."""
    try:
        st = json.loads((run / STATE).read_text())
    except (OSError, ValueError):
        return None
    return st if st.get("configs_sha") == hashlib.sha1((run / "configs.json").read_bytes()).hexdigest() else None


@contextlib.contextmanager
def pass_globals():
    """The router's pass globals (SR_PULSE, MEM_INIT, OPTS, CHAINS) put back at the end (route,
    pack, tail), so that a pass never changes the next one in the same process."""
    from fabtest.patterns.config import fab_router as fr
    keep = {k: getattr(fr, k) for k in ("SR_PULSE", "MEM_INIT", "OPTS", "CHAINS")}
    try:
        yield
    finally:
        for k, v in keep.items():
            setattr(fr, k, v)


def route(spec, run: Path, *args, **kw) -> Path:
    with pass_globals():
        return _route(spec, run, *args, **kw)


def _route(spec, run: Path, n_configs: int, chains: int | None = 2, extend: bool = False, ff=None,
          sr_pulse: bool = False, mem_init: bool = False, opts: dict | None = None,
          inherit: bool = False, resume: bool = False) -> Path:
    """Route n_configs configs into run/configs.json (extend: after the run's configs). opts:
    experiment options (--opt, fab_router.OPTS), recorded in the new pass entry when given.
    extend with inherit (route --extend without --sr-pulse / --mem-init / --opt): those of
    the run's last pass (pass_opts); chains None: the last pass's (2 for a new run).
    run/route_state.json keeps the router's search state with every checkpoint: an extend
    goes on from it as one continuous run would (REVIEW R4); without it (configs from
    compact, pack or an older fabtest) the new configs start from a fresh state. resume: the
    new configs continue the last pass (an interrupted fabtest run), in the same entry."""
    from fabtest.patterns.config import fab_router as fr
    out = run / "configs.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    ff = ff or model(spec)
    apply_caps(ff, spec)
    prior, plog, ppass, state0, base = [], [], [], None, 0
    if extend and out.exists():
        d = json.loads(out.read_text())
        prior, plog = d["configs"], d["log"]
        ppass = d.get("passes") or [{"configs": len(prior), "chains": d["chains"]}]
        po = pass_opts(d)
        if inherit:
            sr_pulse, mem_init, opts = bool(po["sr_pulse"]), bool(po["mem_init"]), po["opts"]
        if chains is None:
            chains = po["chains"]
        if (po["sr_pulse"] or po["mem_init"]) and not (sr_pulse or mem_init):
            print("fabtest route: warning: the run's last pass has an SR pulse, this one does not (--suite, "
                  "--sr-pulse or --mem-init)")
        state0 = _route_state(run)
        if state0 is None:
            print(f"fabtest route: no search state for {out} ({STATE}): the new configs start afresh")
        if resume:
            base = ppass[-1]["configs"]
            ppass = ppass[:-1]
    chains = 2 if chains is None else chains
    fr.CHAINS = chains
    fr.OPTS = dict(opts or {})
    if sr_pulse or mem_init:
        fr.SR_PULSE = 1   # the LUT flops' SR from a pad, 1 in the first vector only
    if mem_init:
        fr.MEM_INIT = 1   # BlockRAM words written in the first vectors, the SR pulse after them
    popts = {"sr_pulse": 1} if fr.SR_PULSE else {}   # the pass entry's options
    if fr.MEM_INIT:
        popts["mem_init"] = 1
    if fr.OPTS:
        popts["opts"] = dict(fr.OPTS)
    if fr.BIDIR != 2:   # FABTEST_BIDIR other than the default: recorded with the pass (R8)
        popts["bidir"] = fr.BIDIR
    t0 = time.time()

    texts: dict = {}

    def save(cs, lg, total, left, state, done=False):   # chains: of the last pass (passes: every pass)
        rest = {"log": plog + lg, "chains": chains,
                "passes": ppass + [{"configs": base + len(cs), "chains": chains, **popts}],
                "items": {"total": total, "shown": total - left}}
        text = _config_set_text(prior + cs, rest, texts)
        (run / STATE).unlink(missing_ok=True)   # never a state that belongs to an older file
        atomic_write_text(out, text)
        atomic_write_json(run / STATE, {"configs_sha": hashlib.sha1(text.encode()).hexdigest(),
                                         "pass_done": done, **state})
    configs, open_work, total, log, hist = fr.route_all(ff, n_configs, prior=prior or None,
                                                        seed=lambda cfg, b: fr.backbone(cfg, b),
                                                        idx0=len(prior) + int(fr.opt("idx0")), checkpoint=save,
                                                        state0=state0)
    done = total - sum(len(v) for v in open_work.values())
    save(configs, log, total, total - done, fr.route_state(ff, hist), done=True)
    tf = run / "route_times.json"   # seconds per phase and config (scripts/scale_report.py)
    old = json.loads(tf.read_text()) if prior and tf.exists() else []
    atomic_write_json(tf, old + fr.TIMES)
    print(f"fabtest route: {len(prior) + len(configs)} configs, {done} of {total} items "
          f"({100 * done / total:.2f}%), {time.time() - t0:.0f} s -> {out}")
    return out


def _stims(spec, cfg_path: Path, only: list[int] | None = None, ff=None, jobs: int = 1, prog=None):
    """The stimuli of a config set (ff: a model of spec to reuse, else one is built; jobs:
    forked workers for the stimuli not yet in the cache)."""
    from fabtest.sim import stimuli as rf
    ff = ff or model(spec)
    return rf.build_stims(ff, cfg_path, only=only, quiet=True, jobs=jobs, prog=prog or rf.STEP)


def netlist_of(work: Path, run: Path) -> Path:
    """The netlist the run's configs are simulated on: work/synth/netlist.json, or with the pads as shared
    pins for the configs of route --opt pindir (sim/pins.py)."""
    from fabtest.sim import pins
    return pins.netlist(work, json.loads((run / "configs.json").read_text()))


def cfg_shas(data: dict) -> list[str]:
    """Per config of a config set, the sha1 of its JSON (sorted keys): a drop-mode fault
    simulation (sample.json "cfg_shas") whose list is a prefix of the run's is appended to
    (only the new configs simulated), not retired. A stimulus depends on its config and its
    index only (stimuli.build_stim), so equal prefixes give equal columns."""
    return [hashlib.sha1(json.dumps(c, sort_keys=True).encode()).hexdigest() for c in data["configs"]]


def _appends(old: dict, new: dict) -> bool:
    """Both in drop mode, and old's configs a strict prefix of new's (cfg_shas)."""
    o, n = old.get("cfg_shas"), new.get("cfg_shas")
    return bool(old.get("drop") and new.get("drop") and isinstance(o, list) and isinstance(n, list)
                and len(o) < len(n) and n[:len(o)] == o)


def _inputs_meta(work: Path, run: Path, vectors: int) -> dict:
    """What a fault simulation is simulated from (sample.json): the configs, the netlist
    (content hash), the random vectors, the kernel and its mode, the stimulus / model code
    (stimuli.code_key, the content of what stimuli._code_hash covers), the spec with its
    [bels] opaque list (the model's expected values: REVIEW 1.8)."""
    from fabtest import spec as specmod, synth
    from fabtest.sim import stimuli
    from fabtest.sim.fastsim import fastsim
    sd = json.dumps(specmod.load(work).d, sort_keys=True).encode()
    env = {k: os.environ[k] for k in SAME_RESULT_ENV if os.environ.get(k)}
    return {"configs": hashlib.sha1((run / "configs.json").read_bytes()).hexdigest(),
            "netlist": synth.netlist_key(work), "vectors": vectors, "kernel": fastsim.kernel_key(),
            "osc": fastsim.osc_mode(), "limit_factor": LIMIT_FACTOR,
            "stim": stimuli.code_key(), "spec": hashlib.sha1(sd).hexdigest()[:16], **({"env": env} if env else {})}


# switches that change how a fault simulation runs, not its result (FABTEST_PRUNE checks itself
# with canaries, FABTEST_SEQ_GEN=check with the interpreter): recorded in sample.json when set,
# never a reason to simulate again (_stale)
SAME_RESULT_ENV = ("FABTEST_PRUNE", "FABTEST_PRUNE_CANARY", "FABTEST_SEQ_GEN")


_INPUT_KEYS = {"configs": "other configs", "of": "another fault list", "kernel": "another fault-simulation kernel",
               "osc": "another FASTSIM_OSC mode", "limit_factor": "another step limit",
               "stim": "other stimulus / model code", "program": "another clocking", "spec": "another spec or [bels] opaque list"}


def _stale(old: dict, new: dict, work: Path) -> tuple[str, str] | None:
    """Why the chunks of a stored sample.json (old) do not belong to new: ("inputs", why)
    when what they were simulated from changed (they are wrong now), ("sample", why) when
    another sample is asked for (they are right for theirs), None when they belong. A key
    an older fabtest did not write is not compared. ("append", why): drop mode, the same
    sample and inputs, and the stored configs a strict prefix of the new ones (cfg_shas):
    the stored columns stay, only the new configs are simulated (_faultsim_drop)."""
    from fabtest import synth
    if "netlist" in old and not synth.netlist_ok(work, old["netlist"]):
        return "inputs", "another netlist"
    app = _appends(old, new)
    if not app and "cfg_shas" in old and "cfg_shas" in new and old["cfg_shas"] != new["cfg_shas"]:
        return "inputs", "other configs"
    for k, why in _INPUT_KEYS.items():
        if app and k == "configs":
            continue
        if k in old and k in new and old[k] != new[k]:
            return "inputs", why
    if "vectors" in new and old.get("vectors", 54) != new["vectors"]:   # older runs: 54 random vectors
        return "inputs", "another [vectors] random"
    if any(k in new and old.get(k) != new[k] for k in ("seed", "n", "chunk")):
        return "sample", (f"another sample (seed {old.get('seed')}, {old.get('n')} of {old.get('of')} faults, "
                          f"chunks of {old.get('chunk')})")
    if "seed" in new and bool(old.get("drop")) != bool(new.get("drop")):   # a sample asked for: its mode too
        return "sample", "another mode (" + ("drop mode" if old.get("drop") else "every config simulated") + ")"
    if "seed" in new and old.get("states", 0) != new.get("states", 0):
        return "sample", f"another number of power-up states ({old.get('states', 0)})"
    if app:
        return "append", f"{len(old['cfg_shas'])} configs simulated, {len(new['cfg_shas'])} in the run"
    return None


def _retire(fdir: Path, why: str) -> Path | None:
    """Move a fault simulation that no longer belongs to the run (its chunks, sample.json,
    the untestable proof, the columns of an unfinished drop-mode run) to faultsim/stale/<time>/
    instead of deleting it."""
    files = [p for p in fdir.iterdir() if p.is_file() and (p.name.startswith("chunk_") or p.name in (
        "sample.json", "configs.json", "untestable.csv", "untestable.json", "curve.json"))]
    n = sum(p.name.startswith("chunk_") and p.suffix == ".csv" for p in files)
    if (fdir / "drop").is_dir():   # faultsim --drop, killed before its chunks were written
        files.append(fdir / "drop")
    if not n and not (fdir / "drop").is_dir():
        return None
    dest = fdir / "stale" / time.strftime("%Y%m%d-%H%M%S")
    k = 1
    while dest.exists():
        dest = dest.with_name(f"{dest.name.split('_')[0]}_{k}")
        k += 1
    dest.mkdir(parents=True)
    for p in sorted(files, key=lambda p: p.name == "sample.json"):   # last: what is left still says whose it is
        p.rename(dest / p.name)
    print(f"fabtest faultsim: {n} chunks" + (" and the drop-mode columns" if (dest / "drop").exists() else "")
          + f" of {why} moved to {dest}", flush=True)
    return dest


def sample_faults(work: Path, sample: int, seed: int) -> tuple[int, list[int], dict[int, dict]]:
    """The fault list's length, the sampled indices (sample 0: all) and {index: fault} of those
    only: a large fabric's whole list as dicts takes gigabytes."""
    p = work / "synth" / "faults.csv"
    with p.open(newline="") as fh:
        of = sum(1 for _ in csv.reader(fh)) - 1
    n = min(sample, of) if sample else of
    smp = sorted(random.Random(seed).sample(range(of), n)) if n < of else list(range(n))
    want = set(smp)
    with p.open(newline="") as fh:
        r = csv.reader(fh)
        head = next(r)
        return of, smp, {j: dict(zip(head, row)) for j, row in enumerate(r) if j in want}


def switching(nl) -> tuple:
    """(nets that can switch after the config load, nets of the clock network) as net masks. A net
    switches when a flop, a pad or a macro output reaches it through logic: the configuration latches
    and what only they and the frame lines feed do not."""
    import numpy as np
    seen = np.zeros(nl.n_nets, dtype=bool)
    clock = np.zeros(nl.n_nets, dtype=bool)
    clock[list(clock_nets(nl))] = True
    fixed = np.zeros(nl.n_nets, dtype=bool)
    fixed[nl.n_nets - nl.n_const:] = True
    driven = np.zeros(nl.n_nets, dtype=bool)
    driven[nl.out] = True
    for n, b in nl.port_bits.items():
        if n.startswith(("FrameData", "FrameStrobe", "UserCLK")) and not driven[b]:
            fixed[b] = True
    stack = np.flatnonzero(~driven & ~fixed).tolist() + nl.out[nl.type == 5].tolist()   # pads, X sources, flops
    seen[stack] = True
    off, idx, out, typ = nl.rd_off.tolist(), nl.rd_idx.tolist(), nl.out.tolist(), nl.type.tolist()
    while stack:
        x = stack.pop()
        for i in idx[off[x]:off[x + 1]]:
            o = out[i]
            if typ[i] != 5 and not seen[o]:
                seen[o] = True
                stack.append(o)
    return seen & ~clock, clock


def transition_faults(work: Path, nl, sample: int, seed: int) -> tuple[int, list[int], dict[int, dict], dict]:
    """sample_faults for transition faults: the fault list without the nets that cannot switch and
    the clock network (a late edge is not a late value), and how many faults those are."""
    can, clock = switching(nl)
    ids, left = [], Counter()
    with (work / "synth" / "faults.csv").open(newline="") as fh:
        r = csv.reader(fh)
        col = next(r).index("net")
        for j, row in enumerate(r):
            b = nl.net_bit.get(row[col])
            if b is not None and can[b]:
                ids.append(j)
            else:
                left["clock network" if b is not None and clock[b] else "cannot switch"] += 1
    n = min(sample, len(ids)) if sample else len(ids)
    smp = sorted(random.Random(seed).sample(ids, n)) if n < len(ids) else ids
    want = set(smp)
    with (work / "synth" / "faults.csv").open(newline="") as fh:
        r = csv.reader(fh)
        head = next(r)
        return len(ids), smp, {j: dict(zip(head, row)) for j, row in enumerate(r) if j in want}, dict(left)


def faultsim(spec, work: Path, run: Path, *args, prog=None, **kw) -> Path:
    """_faultsim, one process at a time per run and program."""
    from fabtest.sim import stimuli
    prog = prog or stimuli.STEP
    with only_one(run / prog.dir / ".lock", f"fabtest faultsim: another process simulates {run / prog.dir}"):
        return _faultsim(spec, work, run, *args, prog=prog, **kw)


def _faultsim(spec, work: Path, run: Path, sample: int = 2000, seed: int = 1, chunk: int = 2000, jobs: int = 4,
             force: bool = False, drop: bool = False, ff=None, nl=None, states: int | None = None,
             prog=None) -> Path:
    """Sampled fault simulation of every config that passes the fault-free check. A chunk
    that exists is not run again. Chunks of other configs, another netlist or kernel are
    moved to faultsim/stale/; a run that holds another sample is refused (force: moved
    aside as well). drop: fault dropping (_faultsim_drop), sample.json "drop": true and
    "cfg_shas"; a drop-mode simulation of a prefix of the run's configs is appended to.
    ff / nl (drop mode): a model of spec and the fastsim.Netlist to reuse (fabtest tail).
    states: also detected is a fault found from every one of that many random power-up states
    (_from_states; default: STATES on hardened tiles, else 0).
    prog: a stimuli.Program: another clocking, transition faults; each has its own directory."""
    from fabtest.sim import stimuli
    from fabtest.sim.fastsim import fastsim
    states = _states(work, states)
    prog = prog or stimuli.STEP
    fdir = run / prog.dir
    fdir.mkdir(parents=True, exist_ok=True)
    if faultsim_done(work, run, sample, seed, chunk, drop, states, prog):
        print(f"fabtest faultsim: {fdir} is up to date")
        return fdir
    left = {}
    if prog.faults == "transition":
        nl = nl or fastsim.Netlist("fabtest", netlist_of(work, run))
        of, smp, faults, left = transition_faults(work, nl, sample, seed)
    else:
        of, smp, faults = sample_faults(work, sample, seed)
    n = len(smp)
    meta = {"seed": seed, "n": n, "of": of, "chunk": chunk,
            **_inputs_meta(work, run, spec.cfg["vectors"]["random"]), **({"drop": True} if drop else {}),
            **({"states": states} if states else {}), **prog.meta(), **({"left": left} if left else {})}
    if drop:
        meta["cfg_shas"] = cfg_shas(json.loads((run / "configs.json").read_text()))
    old = fdir / "sample.json"
    if old.exists():
        why = _stale(json.loads(old.read_text()), meta, work)
        if why and why[0] == "sample" and not force and (any(fdir.glob("chunk_*.csv"))
                                                         or any(fdir.glob("drop/col_*.json"))):
            raise SystemExit(f"fabtest faultsim: {run} holds the fault simulation of {why[1]}; "
                             "use another --run for this one, or --force to move the old one aside")
        if why and why[0] == "append":
            print(f"fabtest faultsim: drop mode, append: {why[1]}", flush=True)
        elif why:
            _retire(fdir, why[1])
    elif any(fdir.glob("chunk_*.csv")):   # results without their sample.json
        _retire(fdir, "an unknown sample")
    atomic_write_json(old, meta)
    if drop:
        return _faultsim_drop(spec, work, run, meta, faults, smp, jobs, ff=ff, nl=nl, prog=prog)
    stims = _stims(spec, run / "configs.json", jobs=jobs, prog=prog)
    nl = nl or fastsim.Netlist("fabtest", netlist_of(work, run))
    ff_res = fastsim.fault_free(nl, stims, jobs)
    keep = []
    for st in stims:
        err = ff_res[st.name]
        if err is None:
            keep.append(st)
        else:
            print(f"  left out {st.name}: {err}", flush=True)
    print(f"fabtest faultsim: {len(keep)} of {len(stims)} configs pass the fault-free check{_x_lost(nl)}", flush=True)
    if not keep:
        raise SystemExit("fabtest faultsim: no config passes the fault-free check (see above)")
    atomic_write_json(fdir / "configs.json", {"kept": [s.name for s in keep],
                                              "left_out": [s.name for s in stims if s not in keep]})
    names = [s.name for s in keep]
    for i in range(0, n, chunk):
        path = fdir / f"chunk_{i // chunk:04d}.csv"
        if path.exists():
            continue
        fl = [faults[j] for j in smp[i:i + chunk]]
        t0 = time.time()
        cfgs, stat = fastsim.run_faults("fabtest", keep, fl, jobs, limit_factor=LIMIT_FACTOR, nl=nl, quiet=True)
        if states:
            _from_states(nl, model(spec), keep, fl, stat, jobs, states)
        with atomic_open(path, "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["id", "path", "polarity", *names])
            for f, st in zip(fl, stat):
                w.writerow([f["id"], f["path"], f["polarity"], *[st[c] for c in names]])
        print(f"  chunk {i // chunk}: {len(fl)} faults in {time.time() - t0:.0f} s", flush=True)
    return fdir


BATCH = 64 * 8 - 1   # faults per kernel batch (fastsim.run_faults, W = 8)


def _prior_cols(fdir: Path, meta: dict, faults: dict, smp: list) -> list[dict]:
    """Append (drop mode): the columns the run's chunks already hold, when faultsim/
    configs.json names them by cfg_shas and those are a prefix of meta's; [] otherwise.
    Read per chunk by column name (a chunk rewritten by an append that was killed has more
    columns: the prior ones are the same)."""
    try:
        kc = json.loads((fdir / "configs.json").read_text())
    except (OSError, ValueError):
        return []
    ps, want = kc.get("cfg_shas"), meta.get("cfg_shas") or []
    chunks = sorted(fdir.glob("chunk_*.csv"))
    if not ps or not chunks or len(ps) > len(want) or want[:len(ps)] != ps:
        return []
    left = set(kc.get("left_out") or ())
    names = [f"FF{c:02d}" for c in range(len(ps))]
    st = {nm: [] for nm in names if nm not in left}
    ids = []
    for p in chunks:
        with p.open() as fh:
            r = csv.DictReader(fh)
            if any(nm not in r.fieldnames for nm in st):
                return []
            for row in r:
                ids.append(row["id"])
                for nm, col in st.items():
                    col.append(row[nm])
    if ids != [faults[j]["id"] for j in smp]:
        return []
    return [{"name": nm, "left_out": "left out by the fault-free check (an earlier faultsim)" if nm in left else None,
             "status": None if nm in left else "".join(st[nm])} for nm in names]


def _faultsim_drop(spec, work: Path, run: Path, meta: dict, faults: dict, smp: list, jobs: int,
                   ff=None, nl=None, prog=None) -> Path:
    """Fault simulation with fault dropping, config-major: per config (in order) its stimulus
    and the fault-free check as in full mode, then only the sampled faults that no earlier
    config detects (D), all of them in one fastsim.run_faults call. Configs are taken one at
    a time while those faults fill 2 x jobs kernel batches, else in groups that do; a fault a
    config of the group detects is "-" (not simulated) in the later ones, so the result does
    not depend on the grouping or jobs. Each config's column is kept in faultsim/drop/
    col_<i>.json (keyed by the sample and inputs, and by the configs up to it: cfg_shas)
    until the chunks are written: a killed run resumes after its last complete column.
    Append: the columns of the configs the chunks already hold (_prior_cols) are kept, only
    the configs after them are simulated, on the faults those leave undetected; the result
    is the one a run from scratch gives. The chunks have the full-mode layout with "-" where
    a fault was not simulated; curve.json the coverage after each config (first detections).
    The fault-free check of a group is the one run_faults makes on every config's fault-free
    lane (_drop_group); fastsim.fault_free only when that fails, to name the configs."""
    from fabtest.sim import stimuli as rf
    from fabtest.sim.fastsim import fastsim
    prog = prog or rf.STEP
    fdir = run / prog.dir
    ddir = fdir / "drop"
    data = json.loads((run / "configs.json").read_text())
    shas = meta.get("cfg_shas") or cfg_shas(data)
    key = hashlib.sha1(json.dumps({k: v for k, v in meta.items() if k not in ("configs", "cfg_shas", "env")},
                                  sort_keys=True).encode()).hexdigest()

    def upto(c):   # the configs up to c: a column depends on them (dropping) and on nothing later
        return hashlib.sha1("".join(shas[:c + 1]).encode()).hexdigest()
    n_cfg, n = len(data["configs"]), len(smp)
    cols: list[dict] = _prior_cols(fdir, meta, faults, smp)   # name, left_out (error or None), status
    n_prior = len(cols)
    for c in range(n_prior, n_cfg):   # resume: the complete columns of this sample, in order
        try:
            m = json.loads((ddir / f"col_{c:04d}.json").read_text())
        except (OSError, ValueError):
            break
        if m.get("key") != key or m.get("index") != c or m.get("upto") != upto(c) or \
                (m["left_out"] is None and len(m["status"]) != n):
            break
        cols.append(m)
    if len(cols) == n_prior and ddir.exists():
        shutil.rmtree(ddir)   # columns of another sample or other inputs (sample.json was replaced)
    ddir.mkdir(parents=True, exist_ok=True)
    det = bytearray(n)
    for m in cols:
        for j, v in enumerate(m["status"] or ()):
            if v == "D":
                det[j] = 1
    if n_prior:
        print(f"fabtest faultsim: drop mode, append: {n_prior} configs in the chunks ({sum(det)} of {n} "
              f"faults detected), {n_cfg - n_prior} new", flush=True)
    if len(cols) > n_prior:
        print(f"fabtest faultsim: drop mode, {len(cols)} of {n_cfg} configs done before, resumed", flush=True)
    nl = nl or fastsim.Netlist("fabtest", netlist_of(work, run))
    ff = ff or model(spec)
    t_all = time.time()
    c = len(cols)
    while c < n_cfg:
        todo = [j for j in range(n) if not det[j]]
        batches = max(1, -(-len(todo) // BATCH))
        g = 1 if batches >= 2 * jobs else min(n_cfg - c, -(-2 * jobs // batches))
        group = list(range(c, c + g))
        t0 = time.time()
        stims = rf.build_stims_at(ff, data, group, jobs, prog)
        ffr, stat = _drop_group_pruned(nl, ff, stims, [faults[smp[j]] for j in todo], jobs, batches)
        if meta.get("states"):
            _from_states(nl, ff, [st for st in stims if ffr[st.name] is None], [faults[smp[j]] for j in todo], stat, jobs,
                         meta["states"])
        for st in stims:
            if ffr[st.name] is not None:
                print(f"  left out {st.name}: {ffr[st.name]}", flush=True)
                m = {"key": key, "index": c, "upto": upto(c), "name": st.name, "left_out": ffr[st.name],
                     "status": None}
            else:
                s = ["-"] * n
                for t, j in enumerate(todo):
                    if not det[j]:   # not detected by an earlier config of the group
                        s[j] = stat[t][st.name]
                new = 0
                for j, v in enumerate(s):
                    if v == "D":
                        det[j] = 1
                        new += 1
                m = {"key": key, "index": c, "upto": upto(c), "name": st.name, "left_out": None,
                     "status": "".join(s)}
                print(f"  {st.name}: {sum(v != '-' for v in s)} faults simulated, {new} first detected, "
                      f"{100 * sum(det) / max(n, 1):.2f}% ({time.time() - t0:.0f} s)", flush=True)
            atomic_write_json(ddir / f"col_{c:04d}.json", m)
            cols.append(m)
            c += 1
    kept = [m for m in cols if m["left_out"] is None]
    if not kept:
        raise SystemExit("fabtest faultsim: no config passes the fault-free check (see above)")
    print(f"fabtest faultsim: {len(kept)} of {n_cfg} configs pass the fault-free check{_x_lost(nl)}; drop mode, "
          f"{time.time() - t_all:.0f} s", flush=True)
    chunk = meta["chunk"]
    for i in range(0, n, chunk):
        with atomic_open(fdir / f"chunk_{i // chunk:04d}.csv", "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["id", "path", "polarity", *[m["name"] for m in kept]])
            for j in range(i, min(i + chunk, n)):
                f = faults[smp[j]]
                w.writerow([f["id"], f["path"], f["polarity"], *[m["status"][j] for m in kept]])
    curve, done = [], 0
    for m in kept:
        new = m["status"].count("D")
        done += new
        curve.append({"config": m["name"], "new": new, "detected": done,
                      "coverage": round(100 * done / max(n, 1), 4)})
    atomic_write_json(fdir / "curve.json", {"faults": n, "curve": curve,
                                            "left_out": [m["name"] for m in cols if m["left_out"] is not None]})
    atomic_write_json(fdir / "configs.json", {"kept": [m["name"] for m in kept],
                                              "left_out": [m["name"] for m in cols if m["left_out"] is not None],
                                              "cfg_shas": shas[:len(cols)]})
    shutil.rmtree(ddir)   # the chunks hold every column now
    return fdir


STATES = 8   # power-up states a fault must be detected from, on hardened tiles


def _states(work: Path, states: int | None) -> int:
    from fabtest.synth import hardened
    return (STATES if hardened.active(work) else 0) if states is None else states


def _from_states(nl, ff, stims: list, fl: list, stat: list, jobs: int, states: int) -> None:
    """Status D also for the faults of fl that a config detects from every one of `states`
    random power-up states (fastsim.by_states), set after the config load, before the clocks that settle
    the constant LUTs. The three-valued
    simulation comes first and what it detects stays detected. Each config takes only the faults
    that no earlier one of stims detects."""
    from fabtest.sim.fastsim import fastsim
    items = [(nl.net_bit[f["net"]], int(f["polarity"])) for f in fl]
    done: set[int] = set()
    for st in stims:
        done |= {t for t, s in enumerate(stat) if s[st.name] == "D"}
        todo = [t for t in range(len(fl)) if t not in done]
        try:
            hit = fastsim.by_states(nl, st, [items[t] for t in todo], st.n_write, states, jobs, LIMIT_FACTOR)
        except RuntimeError as e:
            raise SystemExit(f"fabtest faultsim: from a random power-up state, {e}") from None
        for t, h in zip(todo, hit):
            if h:
                stat[t][st.name] = "D"
                done.add(t)


def _x_lost(nl) -> str:
    """Hardened tiles: the share of the expected output values that the gates leave X."""
    lost, n = (sum(v[k] for v in nl.x_lost.values()) for k in (0, 1))
    return f" ({100 * lost / n:.1f}% of the expected values are X in the hardened gates)" if n else ""


def _drop_group_pruned(nl, ff, stims: list, fl: list, jobs: int, batches: int) -> tuple[dict, list]:
    """_drop_group, pruned (sim/fsim2/prune.py; FABTEST_PRUNE=0: not) when the faults fill at least two
    kernel batches: per config of the group, the pairs that cannot change a sampled output take
    the fault-free lane's status and are not simulated; each config gets its own fault list.
    FABTEST_PRUNE_CANARY=N (per mille, default 10) of them are simulated anyway and must give
    that status (else the run stops). The fault batches of the classified configs run while
    the next ones are classified (W = 1 over the load)."""
    from concurrent.futures import ThreadPoolExecutor
    import numpy as np
    from fabtest.sim.fsim2 import prune
    from fabtest.sim.fastsim import fastsim
    if not prune.enabled() or batches < 2 or not fl:
        return _drop_group(nl, stims, fl, jobs)
    items = [(nl.net_bit[f["net"]], int(f["polarity"])) for f in fl]
    observed = {nl.port_bits[n] for st in stims for n in st.out_names}
    per = int(os.environ.get("FABTEST_PRUNE_CANARY", "10") or 0)
    W = fastsim.lane_words(len(fl), len(stims), jobs)
    eng = fastsim.Engine(nl, stims, W, limit_factor=LIMIT_FACTOR)
    prune._lib()
    prune._static(nl)
    info: list = [None] * len(stims)

    def run(ci, batch):
        return eng.run_one([items[k] for k in batch], ci)

    def plan(ci):   # classify config ci
        st = stims[ci]
        cls = prune.classify(nl, st, items, LIMIT_FACTOR, st.n_load)
        pruned = [t for t, c in enumerate(cls) if c == 0]
        canary = set(pruned[::max(1, 1000 // per)]) if per > 0 and pruned else set()
        sim = [t for t, c in enumerate(cls) if c != 0 or t in canary]
        reps = fastsim.collapse(nl, [items[t] for t in sim], observed, st.edge is not None)
        todo = sorted(set(sim[r] for r in reps))
        step = 64 * W - 1
        bl = [todo[k:k + step] for k in range(0, len(todo), step)] or [[]]   # [] still checks the lane
        info[ci] = (pruned, canary, sim, reps, bl)
        return bl

    try:
        with ThreadPoolExecutor(max_workers=max(1, jobs)) as ex, ThreadPoolExecutor(max_workers=max(1, jobs // 4)) as px:
            futs = []
            for ci, bl in zip(range(len(stims)), px.map(plan, range(len(stims)))):
                futs += [((ci, b), ex.submit(run, ci, b)) for b in bl]
            res = {(ci, tuple(b)): f.result() for (ci, b), f in futs}
    except RuntimeError:
        return _drop_group(nl, stims, fl, jobs)   # a fault-free lane differs: check one by one
    stat = [{} for _ in fl]
    for ci, st in enumerate(stims):
        pruned, canary, sim, reps, bl = info[ci]
        got = {}
        for b in bl:
            got.update(zip(b, res[(ci, tuple(b))]))
        free = "U"   # a pruned pair: P needs an X where the fault-free output is definite (REVIEW 1.4)
        for t in range(len(fl)):
            stat[t][st.name] = free
        for j, t in enumerate(sim):
            s = got[sim[reps[j]]]
            if t in canary and s == "T":   # a loop away from the pads: a label, not a detection
                s = free
            if t in canary and s != free:
                raise SystemExit(f"fabtest faultsim: pruning canary failed on {st.name}: fault {fl[t]['net']} "
                                 f"{fl[t]['polarity']} is {s}, not {free} (run without FABTEST_PRUNE)")
            stat[t][st.name] = s
        print(f"  {st.name}: pruned {len(pruned)} of {len(fl)} faults ({len(canary)} canaries simulated), "
              f"fault-free status {free}", flush=True)
    return {st.name: None for st in stims}, stat


def _drop_group(nl, stims: list, fl: list, jobs: int) -> tuple[dict, list]:
    """Fault-free check and fault simulation of a group of configs (drop mode): (name -> None
    or the error, as fastsim.fault_free; per fault {name: status} of the configs that pass).
    run_faults checks every config's fault-free lane against the model (the check
    fault_free makes); only when that raises are the configs checked one by one and those
    that pass simulated again."""
    from fabtest.sim.fastsim import fastsim
    if fl:
        try:
            _, stat = fastsim.run_faults("fabtest", stims, fl, jobs, limit_factor=LIMIT_FACTOR, nl=nl, quiet=True)
            return {st.name: None for st in stims}, stat
        except RuntimeError:
            pass
    ffr = fastsim.fault_free(nl, stims, jobs)
    keep = [st for st in stims if ffr[st.name] is None]
    stat = []
    if keep and fl:
        _, stat = fastsim.run_faults("fabtest", keep, fl, jobs, limit_factor=LIMIT_FACTOR, nl=nl, quiet=True)
    return ffr, stat


def outdated(spec, work: Path | None, run: Path, fdir: Path) -> str | None:
    """Why a run's fault simulation is not of its configs, netlist and code as they are now."""
    if not (fdir / "sample.json").exists():
        return "an unknown sample"
    if work is None or not (work / "synth" / "netlist.json").exists() or not (run / "configs.json").exists():
        return None
    meta = json.loads((fdir / "sample.json").read_text())
    now = _inputs_meta(work, run, spec.cfg["vectors"]["random"])
    if "cfg_shas" in meta:
        now.update(drop=meta.get("drop"), cfg_shas=cfg_shas(json.loads((run / "configs.json").read_text())))
    why = _stale(meta, now, work)
    return why and why[1]


def _up_to_date(work: Path, run: Path, cmd: str) -> None:
    """Refuse a command that builds on the run's fault simulation when that is of other inputs."""
    from fabtest import config
    meta = json.loads((run / "faultsim" / "sample.json").read_text())
    why = _stale(meta, _inputs_meta(work, run, config.load(work)["vectors"]["random"]), work)
    if why and why[0] == "inputs":
        raise SystemExit(f"fabtest {cmd}: the run's fault simulation is of {why[1]}: run faultsim again")


def is_drop(fdir: Path) -> bool:
    """The run's fault simulation is in drop mode (faultsim --drop): a fault is not simulated
    ("-") after the config that first detects it, so per-config counts are first detections."""
    try:
        return bool(json.loads((fdir / "sample.json").read_text()).get("drop"))
    except (OSError, ValueError):
        return False


def _same_netlist(work: Path, fdir: Path, cmd: str) -> None:
    """Fault ids of a run's fault simulation are those of the netlist it was made with:
    refuse another (newer synth: other fault list) before mapping ids to nets."""
    from fabtest import synth
    meta = json.loads((fdir / "sample.json").read_text())
    with (work / "synth" / "faults.csv").open() as fh:
        n_faults = sum(1 for _ in fh) - 1
    if not synth.netlist_ok(work, meta.get("netlist")) or meta.get("of", n_faults) != n_faults:
        raise SystemExit(f"fabtest {cmd}: the fault simulation is of another netlist "
                         "(fault ids differ): run faultsim again")


def faultsim_done(work: Path, run: Path, sample: int, seed: int, chunk: int, drop: bool = False,
                  states: int | None = None, prog=None) -> bool:
    """Every chunk of this sample is there, for these configs, this netlist, this kernel
    and this many random vectors (fabtest.toml [vectors]), in this mode (drop)."""
    from fabtest.sim import stimuli
    prog = prog or stimuli.STEP
    fdir = run / prog.dir
    f = fdir / "sample.json"
    if not f.exists() or not (fdir / "configs.json").exists():
        return False
    m = json.loads(f.read_text())
    from fabtest import config
    want = {"seed": seed, "chunk": chunk, "n": min(sample, m["of"]) if sample else m["of"],
            **_inputs_meta(work, run, config.load(work)["vectors"]["random"]), **({"drop": True} if drop else {}),
            **({"states": s} if (s := _states(work, states)) else {}), **prog.meta()}
    if drop:
        want["cfg_shas"] = cfg_shas(json.loads((run / "configs.json").read_text()))
    if _stale(m, want, work):
        return False
    if "cfg_shas" in m and json.loads((fdir / "configs.json").read_text()).get("cfg_shas") != m["cfg_shas"]:
        return False   # drop mode: the chunks hold the columns of fewer configs (an append not finished)
    return all((fdir / f"chunk_{i:04d}.csv").exists() for i in range((m["n"] + chunk - 1) // chunk))


CLOCK_NET = re.compile(r"(?:^|\.)(?:Tile_X\d+Y\d+_)?UserCLKo?$|^(?:CLK|UserCLK)$")


def part_of(spec, path: str) -> str:
    """Tile type (or macro module, top-level wiring, or the clock network: a tile's UserCLK
    or UserCLKo segment) a fault path belongs to. Logic of a supertile outside its parts
    counts as the supertile."""
    if CLOCK_NET.search(path):
        return "clock network"
    sup = "|".join(map(re.escape, spec.supertiles)) or "(?!)"
    m = re.match(rf"Tile_X\d+Y\d+_(?:(?:{sup})\.Tile_X\d+Y\d+_)?(\w+?)\.", path)
    if m and (m.group(1) in spec.types or m.group(1) in spec.supertiles):
        return m.group(1)
    for mi in spec.d["top"]["macros"]:
        if path.startswith(mi["inst"] + "."):
            return mi["module"]
    return "top-level wiring"


def work_of(run: Path) -> Path | None:
    """The work dir of a run (its work.json; older runs: build/fabtest/<fabric>), if it exists."""
    from fabtest.paths import REPO
    try:
        w = Path(json.loads((run / "work.json").read_text())["work"])
    except (OSError, ValueError, KeyError):
        w = REPO / "build" / "fabtest" / run.parent.name
    return w if (w / "synth" / "netlist.json").exists() else None


def _undetected(rows, cfgs) -> list[dict]:
    return [r for r in rows if not any(r[c] == "D" for c in cfgs)]


def _checker_key() -> str:
    """The code of the untestability proofs: proofs of another version are made again."""
    from fabtest.sim import graph, untestable as ut
    return hashlib.sha1(Path(ut.__file__).read_bytes() + Path(graph.__file__).read_bytes()).hexdigest()[:16]


def _untestable_ids(work, run: Path, rows, cfgs) -> set[int] | None:
    """Ids proven untestable (run/faultsim/untestable.csv) when it was made for these
    undetected faults, this netlist and this checker; None otherwise."""
    f, m = run / "faultsim" / "untestable.csv", run / "faultsim" / "untestable.json"
    if not f.exists() or not m.exists():
        return None
    from fabtest import synth
    meta = json.loads(m.read_text())
    ids = sorted(int(r["id"]) for r in _undetected(rows, cfgs))
    if meta.get("ids") != hashlib.sha1(json.dumps(ids).encode()).hexdigest() or \
            meta.get("checker") != _checker_key() or \
            (work and not synth.netlist_ok(work, meta.get("netlist"))):
        return None
    return {int(r["id"]) for r in csv.DictReader(f.open()) if r["sat"] == "U"}


_CK = None


def _check_one(item):
    st = _CK.check(item[1], item[2])
    return item[0], (st, _CK.why if st == "U" else "")


def untestable(spec, work: Path, run: Path, jobs: int = 4) -> str:
    """SAT proof per undetected fault of the run (sim/untestable.py): run/faultsim/
    untestable.csv (id, path, polarity, sat: U untestable, T testable in its tile, C not
    decided; why: dead or redundant), then the report with the coverage of the testable faults."""
    global _CK
    import multiprocessing as mp
    from concurrent.futures import ProcessPoolExecutor
    from fabtest import synth
    from fabtest.sim import untestable as ut
    from fabtest.sim.fastsim import fastsim
    fdir = run / "faultsim"
    rows = _rows(fdir)
    if not rows:
        raise SystemExit("fabtest untestable: no fault simulation results (run faultsim first)")
    _same_netlist(work, fdir, "untestable")
    cfgs = [c for c in rows[0] if c not in ("id", "path", "polarity")]
    und = _undetected(rows, cfgs)
    ids = sorted(int(r["id"]) for r in und)
    key = {"ids": hashlib.sha1(json.dumps(ids).encode()).hexdigest(), "netlist": synth.netlist_key(work),
           "checker": _checker_key()}
    done = json.loads((fdir / "untestable.json").read_text()) if (fdir / "untestable.json").exists() else {}
    if done.get("ids") == key["ids"] and done.get("checker") == key["checker"] and synth.netlist_ok(work, done.get("netlist")) \
            and (fdir / "untestable.csv").exists():
        print(f"fabtest untestable: {fdir / 'untestable.csv'} is up to date")
        return report(spec, run)
    try:
        import pysat  # noqa: F401
    except ImportError:
        raise SystemExit("fabtest untestable: needs python-sat (pip install python-sat)")
    nets = {i: None for i in ids}
    with (work / "synth" / "faults.csv").open() as fh:
        for r in csv.DictReader(fh):
            if int(r["id"]) in nets:
                nets[int(r["id"])] = r["net"]
    t0 = time.time()
    nl = fastsim.Netlist("fabtest", netlist_of(work, run))
    _CK = ut.Checker(nl)
    items = [(int(r["id"]), nl.net_bit[nets[int(r["id"])]], int(r["polarity"])) for r in und]
    with ProcessPoolExecutor(max_workers=jobs, mp_context=mp.get_context("fork")) as ex:
        st = dict(ex.map(_check_one, items, chunksize=64))
    (fdir / "untestable.json").unlink(missing_ok=True)   # the marker goes first, comes back last
    with atomic_open(fdir / "untestable.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "path", "polarity", "sat", "why"])
        for r in und:
            w.writerow([r["id"], r["path"], r["polarity"], *st[int(r["id"])]])
    atomic_write_json(fdir / "untestable.json", key)
    c = Counter(v[0] for v in st.values())
    why = Counter(v[1] for v in st.values() if v[0] == "U")
    print(f"fabtest untestable: {len(und)} undetected faults: {c['U']} untestable ({why['dead']} dead, "
          f"{why['redundant']} redundant), {c['T']} testable in their tile, {c['C']} not decided "
          f"({time.time() - t0:.0f} s)")
    return report(spec, run)


def cover(rows: list[dict], cfgs: list[str]) -> list[tuple[str, int, int]]:
    """Greedy set cover of the detected faults: configs in order, each the one that adds the
    most faults not yet detected (ties: the earlier config); (config, new, cumulative) until
    no config adds one."""
    det = {c: {k for k, r in enumerate(rows) if r[c] == "D"} for c in cfgs}
    done, out, left = set(), [], list(cfgs)
    while left:
        c = max(left, key=lambda c: (len(det[c] - done), -cfgs.index(c)))
        new = det[c] - done
        if not new:
            break
        done |= new
        left.remove(c)
        out.append((c, len(new), len(done)))
    return out


_GR = None


def _grade_one(c):
    from fabtest.model import fabric
    ff, data, fg = _GR
    sels = {t: dict(data["configs"][c][ff.tn(t)]) for t in ff.tiles}
    if fg:   # --opt fgrade=1: the grade with the memory reads (patterns/config/fgrade.py)
        from fabtest.patterns.config import fgrade
        shown = fgrade.grade(ff, sels)
    else:
        shown = fabric.grade(ff, sels)
    return c, [(key, sorted(v, key=str)) for key, v in shown.items()]


def item_sets(spec, run: Path, jobs: int = 4, fgrade: bool = False) -> list:
    """Per config of the run, the router items it shows (fabric.grade, the whole fabric; with
    fgrade the grade of --opt fgrade=1): sorted int32 id arrays, cached in run/items.npz (keyed
    by the configs, and by the grade when fgrade)."""
    global _GR
    import multiprocessing as mp
    import numpy as np
    cfg = run / "configs.json"
    key = hashlib.sha1(cfg.read_bytes()).hexdigest() + ("+fgrade" if fgrade else "")
    cache = run / "items.npz"
    if cache.exists():
        z = np.load(cache, allow_pickle=False)
        if str(z["key"]) == key:
            return [z[f"c{i}"] for i in range(int(z["n"]))]
    data = json.loads(cfg.read_text())
    _GR = (model(spec), data, fgrade)
    ids: dict = {}
    out = [None] * len(data["configs"])
    t0 = time.time()
    with mp.get_context("fork").Pool(jobs) as pool:
        for c, shown in pool.imap_unordered(_grade_one, range(len(data["configs"]))):
            out[c] = np.array(sorted(ids.setdefault((k, it), len(ids)) for k, v in shown for it in v),
                              dtype=np.int32)
    _GR = None
    with atomic_open(cache, "wb") as fh:
        np.savez(fh, key=key, n=len(out), **{f"c{i}": a for i, a in enumerate(out)})
    print(f"  graded {len(out)} configs: {len(ids)} items shown ({time.time() - t0:.0f} s)", flush=True)
    return out


def cover_items(sets: list, names: list[str]) -> list[tuple[str, int, int]]:
    """Greedy set cover over item id arrays (lazy: a config's gain only shrinks)."""
    import heapq
    import numpy as np
    n = 1 + max((int(a.max()) for a in sets if len(a)), default=0)
    done = np.zeros(n, dtype=bool)
    heap = [(-len(a), i) for i, a in enumerate(sets)]
    heapq.heapify(heap)
    out, total = [], 0
    while heap:
        g, i = heapq.heappop(heap)
        new = int((~done[sets[i]]).sum())
        if new == 0:
            continue
        if heap and new < -heap[0][0]:
            heapq.heappush(heap, (-new, i))
            continue
        done[sets[i]] = True
        total += new
        out.append((names[i], new, total))
    return out


def compact(spec, work: Path, run: Path, target_pct: float | None = None, max_configs: int | None = None,
            name: str | None = None, by: str = "faults", jobs: int = 4, fgrade: bool = False,
            force: bool = False) -> str:
    """A run with fewer configs (greedy set cover): the fewest configs that detect target_pct %
    of what all of them detect (default 100), or the max_configs best. by="faults": over the
    run's fault simulation (a sample overfits: the configs are chosen on the faults they are
    measured on); by="items": over the router items every config shows in the whole fabric
    (fabric.grade, or with fgrade the grade of --opt fgrade=1, cached in run/items.npz), the
    fault simulation only measures. The new run <run>_c<k> holds them in cover order, renumbered
    FF00.., with the fault simulation columns carried over (report and export work on it
    without simulating again); compact.json the whole cover curve. The new run is never the
    run itself or another run; an earlier compaction of this run is replaced only with force."""
    fdir = run / "faultsim"
    chunks = sorted(fdir.glob("chunk_*.csv"))
    rows = _rows(fdir)
    if by == "faults" and not rows:
        raise SystemExit("fabtest compact: no fault simulation results (run faultsim first, or --by items)")
    drop = bool(rows) and is_drop(fdir)
    if by == "faults" and drop:
        raise SystemExit("fabtest compact: the run's fault simulation is in drop mode (faultsim --drop: a "
                         "config's column holds its first detections only); run faultsim without --drop "
                         "on it, or --by items")
    if rows and not drop:   # the columns go into the new run
        _up_to_date(work, run, "compact")
    n_cfg = len(json.loads((run / "configs.json").read_text())["configs"])
    if by == "items":   # the router items of the whole fabric: no fault sample to overfit
        kept = [c for c in rows[0] if c not in ("id", "path", "polarity")] if rows else [f"FF{i:02d}" for i in range(n_cfg)]
        sets = item_sets(spec, run, jobs, fgrade)
        idx = {f"FF{i:02d}": i for i in range(n_cfg)}
        cfgs = kept
        curve = cover_items([sets[idx[c]] for c in kept], kept)
        if drop:   # first detections only: a subset of the columns would lose faults
            rows = []
    else:
        cfgs = [c for c in rows[0] if c not in ("id", "path", "polarity")]
        curve = cover(rows, cfgs)
    final = curve[-1][2] if curve else 0
    if max_configs:
        k = min(max_configs, len(curve))
    else:
        goal = final * (100.0 if target_pct is None else target_pct) / 100
        k = next((i + 1 for i, e in enumerate(curve) if e[2] >= goal - 1e-9), len(curve))
    pick = [c for c, _, _ in curve[:k]]
    data = json.loads((run / "configs.json").read_text())
    idx = {f"FF{i:02d}": i for i in range(len(data["configs"]))}
    out = run.parent / (name or f"{run.name}_c{k}")
    if out.resolve() == run.resolve():
        raise SystemExit(f"fabtest compact: --to {out.name} is the run itself: choose another name")
    if out.exists():
        prev = out / "compact.json"
        try:
            ours = json.loads(prev.read_text()).get("from") == str(run)
        except (OSError, ValueError):
            ours = False
        if not ours:
            raise SystemExit(f"fabtest compact: {out} exists and is not a compaction of {run.name}: "
                             "choose another --to")
        if not force:
            raise SystemExit(f"fabtest compact: {out} holds an earlier compaction of {run.name}: "
                             "--force to make it again, or another --to")
        shutil.rmtree(out)   # an earlier compaction of this run: made again from the run
    (out / "faultsim").mkdir(parents=True)
    from fabtest.sim import stimuli
    ff = model(spec) if spec is not None and any(idx[c] != i for i, c in enumerate(pick)) else None
    new = {"configs": [stimuli.numbered(ff, data["configs"][idx[c]], idx[c]) if ff and idx[c] != i else data["configs"][idx[c]]
                       for i, c in enumerate(pick)],
           "log": [{"from": c, **(data.get("log") or [{}] * len(data["configs"]))[idx[c]]} for c in pick],
           "chains": data.get("chains"), "compacted_from": str(run)}
    atomic_write_text(out / "configs.json", json.dumps(new, indent=0))
    if (run / "work.json").exists():
        shutil.copy(run / "work.json", out / "work.json")
    ren = {c: f"FF{i:02d}" for i, c in enumerate(pick)}
    for p in chunks if rows else ():
        with p.open() as fh:
            rs = list(csv.DictReader(fh))
        with atomic_open(out / "faultsim" / p.name, "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["id", "path", "polarity", *ren.values()])
            for r in rs:
                w.writerow([r["id"], r["path"], r["polarity"], *[r[c] for c in pick]])
    if rows:
        meta = json.loads((fdir / "sample.json").read_text())
        meta["configs"] = hashlib.sha1((out / "configs.json").read_bytes()).hexdigest()
        atomic_write_json(out / "faultsim" / "sample.json", meta)
        atomic_write_json(out / "faultsim" / "configs.json", {"kept": list(ren.values()), "left_out": []})
    marks = {m: next(i + 1 for i, e in enumerate(curve) if e[2] >= final * m / 100) for m in (90, 95, 99, 100)} if curve else {}
    atomic_write_text(out / "compact.json", json.dumps({"from": str(run), "by": by, "faults": len(rows),
                                                        "detected": final, "configs": len(cfgs), "curve": curve,
                                                        "picked": k, "configs_for_pct": marks}, indent=0))
    unit = "router items" if by == "items" else "faults"
    if by == "items":
        n = final
        L = [f"fabtest compact: {len(cfgs)} configs show {final} router items; {k} kept "
             f"({100 * curve[k - 1][2] / max(final, 1):.2f}% of them) -> {out}" if curve else "fabtest compact: nothing shown"]
        if rows:
            fk = sum(any(r[c] == "D" for c in pick) for r in rows)
            fa = sum(any(r[c] == "D" for c in cfgs) for r in rows)
            L.append(f"  faults of the run's simulation: {100 * fk / len(rows):.2f}% with them, "
                     f"{100 * fa / len(rows):.2f}% with all")
        elif drop:
            L.append("  the run's fault simulation (drop mode) is not carried over: run faultsim on the new run")
    else:
        n = len(rows)
        L = [f"fabtest compact: {len(cfgs)} configs detect {final} of {n} {unit} ({100 * final / n:.2f}%); "
             f"{k} kept ({100 * curve[k - 1][2] / n:.2f}%) -> {out}" if curve else "fabtest compact: nothing detected"]
    L += [f"  {m:3d}% of it: {c} configs" for m, c in marks.items()]
    text = "\n".join(L) + "\n"
    print(text, end="")
    return text


@pass_globals()
def pack(spec, work: Path, run: Path, n_configs: int = 8, name: str | None = None, time_limit: float = 300,
         types: list[str] | None = None, jobs: int = 4, solver: str = "cpsat", kinds=("mux",),
         opts: dict | None = None, weights: str | None = None, order: str = "weight", force: bool = False) -> Path:
    """n_configs more configs for the faults the run's fault simulation leaves undetected
    (fault-targeted bin packing, patterns.config.pack; types: only faults of these tile types).
    The new configs take the options of the run's last pass (pass_opts: chains, SR pulse,
    mem-init, --opt), opts on top of them; the new pass entry records them.
    The new run <run>_p<k> holds the run's configs and the new ones; its fault simulation is
    the run's, with columns of the new configs added (only they are simulated). The new run is
    never the run itself or another run; an earlier packing of this run is replaced only with
    force.
    A drop-mode fault simulation (faultsim --drop, with cfg_shas) is appended to instead:
    the new configs only on the sampled faults the run leaves undetected. weights: a
    fabtest gaps JSON (the fault dictionary: pack.fault_weights codes=); order / solver
    "hint": pack._solve."""
    from fabtest.patterns.config import fab_router as fr
    from fabtest.patterns.config import pack as pk
    from fabtest.sim.fastsim import fastsim
    fdir = run / "faultsim"
    chunks = sorted(fdir.glob("chunk_*.csv"))
    if not chunks:
        raise SystemExit("fabtest pack: no fault simulation results (run faultsim first)")
    _same_netlist(work, fdir, "pack")
    _up_to_date(work, run, "pack")   # else the new configs' columns would be simulated from other inputs
    meta = json.loads((fdir / "sample.json").read_text())
    states = meta.get("states", 0)
    out = run.parent / (name or f"{run.name}_p{n_configs}")
    if out.resolve() == run.resolve():
        raise SystemExit(f"fabtest pack: --to {out.name} is the run itself: choose another name")
    if out.exists():
        try:
            ours = json.loads((out / "pack.json").read_text()).get("from") == str(run)
        except (OSError, ValueError):
            ours = False
        if not ours:
            raise SystemExit(f"fabtest pack: {out} exists and is not a packing of {run.name}: choose another --to")
        if not force:
            raise SystemExit(f"fabtest pack: {out} holds an earlier packing of {run.name}: "
                             "--force to make it again, or another --to")
    t0 = time.time()
    data = json.loads((run / "configs.json").read_text())
    rows = _rows(fdir)
    cols = [c for c in rows[0] if c not in ("id", "path", "polarity")]
    with (work / "synth" / "faults.csv").open() as fh:
        faults = {f["id"]: f for f in csv.DictReader(fh)}
    und = [faults[r["id"]] for r in rows if not any(r[c] == "D" for c in cols)
           and (not types or part_of(spec, r["path"]) in types)]
    ff = model(spec)
    apply_caps(ff, spec)
    po = pass_opts(data)   # the run's last pass: the new configs are routed as it was
    fr.CHAINS = po["chains"]
    if po["sr_pulse"] or po["mem_init"]:
        fr.SR_PULSE = 1
    if po["mem_init"]:
        fr.MEM_INIT = 1
    fr.OPTS = {**po["opts"], **(opts or {})}
    nl = fastsim.Netlist("fabtest", netlist_of(work, run))
    print(f"fabtest pack: {len(data['configs'])} configs, {len(und)} of {len(rows)} sampled faults undetected"
          + (f" in {', '.join(types)}" if types else ""), flush=True)
    codes = pk.load_codes(ff, weights) if weights else None
    new, log, info = pk.pack(ff, data["configs"], nl, und, n_configs, time_limit, jobs, solver=solver, kinds=kinds,
                             codes=codes, order=order)
    if out.exists():
        shutil.rmtree(out)   # an earlier packing of this run: made again from the run
    (out / "faultsim").mkdir(parents=True)
    if (run / "work.json").exists():
        shutil.copy(run / "work.json", out / "work.json")
    passes = data.get("passes") or [{"configs": len(data["configs"]), "chains": data.get("chains")}]
    atomic_write_text(out / "configs.json", json.dumps({
        "configs": data["configs"] + new, "log": (data.get("log") or []) + log, "chains": fr.CHAINS,
        "passes": passes + [{"configs": len(new), "chains": fr.CHAINS, "packed": True,
                             **({"sr_pulse": 1} if fr.SR_PULSE else {}), **({"mem_init": 1} if fr.MEM_INIT else {}),
                             **({"opts": dict(fr.OPTS)} if fr.OPTS else {})}],
        "packed_from": str(run)}, indent=0))
    if meta.get("drop") and "cfg_shas" in meta:   # drop mode: appended, the new configs on the undetected faults
        for p in [*chunks, fdir / "sample.json", fdir / "configs.json"]:
            shutil.copy(p, out / "faultsim" / p.name)
        faultsim(spec, work, out, meta["n"], meta["seed"], meta["chunk"], jobs, drop=True, ff=ff, nl=nl, states=states)
        rows2 = _rows(out / "faultsim")
        names = [c for c in rows2[0] if c not in ("id", "path", "polarity") and c not in cols]
        got = sum(1 for r in rows2 if any(r[c] == "D" for c in names))
        cov0 = sum(any(r[c] == "D" for c in cols) for r in rows)
        info.update({"from": str(run), "configs": len(new), "detected_before": cov0, "newly_detected": got,
                     "sampled": len(rows), "seconds": round(time.time() - t0), "drop_append": True,
                     **({"weights": str(weights)} if weights else {}), **({"order": order} if order != "weight" else {})})
        atomic_write_text(out / "pack.json", json.dumps(info, indent=0))
        print(f"fabtest pack: {len(new)} configs packed, {got} of {len(und)} undetected faults now detected; "
              f"sample {100 * cov0 / len(rows):.2f}% -> {100 * (cov0 + got) / len(rows):.2f}% "
              f"({time.time() - t0:.0f} s) -> {out}", flush=True)
        return out
    # fault simulation of the new configs only, on the run's sample
    idx = list(range(len(data["configs"]), len(data["configs"]) + len(new)))
    stims = _stims(spec, out / "configs.json", only=idx)
    ffr = fastsim.fault_free(nl, stims, jobs)
    keep = [st for st in stims if ffr[st.name] is None]
    for st in stims:
        if ffr[st.name] is not None:
            print(f"  left out {st.name}: {ffr[st.name]}", flush=True)
    kept0 = json.loads((fdir / "configs.json").read_text())
    names = [st.name for st in keep]
    for p in chunks:
        with p.open() as fh:
            rs = list(csv.DictReader(fh))
        fl = [faults[r["id"]] for r in rs]
        _, stat = fastsim.run_faults("fabtest", keep, fl, jobs,
                                     limit_factor=LIMIT_FACTOR, nl=nl, quiet=True) if keep else (None, [{} for _ in rs])
        if states and keep:
            _from_states(nl, ff, keep, fl, stat, jobs, states)
        with atomic_open(out / "faultsim" / p.name, "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["id", "path", "polarity", *cols, *names])
            for r, st in zip(rs, stat):
                w.writerow([r["id"], r["path"], r["polarity"], *[r[c] for c in cols], *[st[c] for c in names]])
    meta["configs"] = hashlib.sha1((out / "configs.json").read_bytes()).hexdigest()
    atomic_write_json(out / "faultsim" / "sample.json", meta)
    atomic_write_json(out / "faultsim" / "configs.json",
                      {"kept": kept0["kept"] + names, "left_out": kept0["left_out"] + [st.name for st in stims if st not in keep]})
    rows2 = _rows(out / "faultsim")
    got = sum(1 for r in rows2 if not any(r[c] == "D" for c in cols) and any(r[c] == "D" for c in names))
    cov0 = sum(any(r[c] == "D" for c in cols) for r in rows)
    info.update({"from": str(run), "configs": len(new), "detected_before": cov0, "newly_detected": got,
                 "sampled": len(rows), "seconds": round(time.time() - t0)})
    atomic_write_text(out / "pack.json", json.dumps(info, indent=0))
    print(f"fabtest pack: {len(new)} configs packed, {got} of {len(und)} undetected faults now detected; "
          f"sample {100 * cov0 / len(rows):.2f}% -> {100 * (cov0 + got) / len(rows):.2f}% "
          f"({time.time() - t0:.0f} s) -> {out}", flush=True)
    return out


def clock_nets(nl) -> set:
    """Nets of the clock network: the flops' clock pins and the buffers / inverters behind them."""
    out = {int(nl.a[i]) for i in range(nl.n_cells) if nl.type[i] == 5}
    stack = list(out)
    while stack:
        d = nl.driver.get(stack.pop())
        if d is not None and nl.type[d] in (2, 3):
            x = int(nl.a[d])
            if x not in out:
                out.add(x)
                stack.append(x)
    return out


def clockcheck(spec, work: Path, run: Path, states: int = 4, n_configs: int = 8, seed: int = 4,
               start: int = 0, jobs: int = 4) -> str:
    """Every fault of the clock network (clock_nets) in n_configs of the run's configs from
    index start (default the first),
    each with `states` random power-up states of the fabric's flops (Tile_* storage, not the
    latches) that no config of the run possibly writes in the faulty run (the others start each
    config with what the one before left: X; all configs count here, in any order): a stuck clock freezes the flops after it, which the
    fault simulation can only call X (P). A fault detected in every state by some config
    counts as detected (an estimate: the power-up check's proof is too slow on a whole
    fabric). run/clock.json."""
    import numpy as np
    from fabtest.sim.fastsim import fastsim, powerup as pu_mod
    t0 = time.time()
    netlist = netlist_of(work, run)
    nl = fastsim.Netlist("fabtest", netlist)
    cn = clock_nets(nl)
    faults = [f for f in csv.DictReader((work / "synth" / "faults.csv").open()) if nl.net_bit.get(f["net"]) in cn]
    data = json.loads((run / "configs.json").read_text())
    n_all = len(data["configs"])
    names = {f"FF{c:02d}" for c in range(min(start, n_all), min(start + n_configs, n_all))}
    if not names:
        raise SystemExit(f"fabtest check clock: no config {start}: the run has {n_all}")
    fc = run / "faultsim" / "configs.json"   # a config the fault simulation left out is not in the test
    left = set(json.loads(fc.read_text()).get("left_out") or ()) if fc.exists() else set()
    every_stim = [c for c in _stims(spec, run / "configs.json", jobs=jobs) if c.name not in left]
    stims = [c for c in every_stim if c.name in names]
    pu = pu_mod.PowerUp(nl, every_stim, netlist, limit_factor=200)
    flops = [k for k in range(len(nl.store)) if not nl.store_is_latch[k] and nl.store_names[k].startswith("Tile_")]
    rnd = random.Random(seed)
    st = [{k: rnd.getrandbits(1) for k in flops} for _ in range(states)]
    # the configs run back to back: a flop some config possibly writes in the faulty run
    # starts the next config with what that one left, not its power-up state; it stays X
    # (REVIEW 1.2). The others hold their power-up state through the whole test.
    base = [(nl.net_bit[f["net"]], int(f["polarity"]), {}) for f in faults]
    fset = set(flops)
    written = [set() for _ in base]

    def writes(ci):   # (index of a fault, the flops this config possibly writes with it)
        c, i = ci
        part = base[i:i + pu_mod.LANES]
        *_, pw = pu.run(c.name, part)
        return [(i + j, fset.intersection(np.nonzero(pu.lane_bit(pw, j + 1))[0].tolist())) for j in range(len(part))]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as ex:
        for got in ex.map(writes, [(c, i) for c in every_stim for i in range(0, len(base), pu_mod.LANES)]):
            for fi, w in got:
                written[fi] |= w
    lanes = [(b, p, {k: v for k, v in st[r].items() if k not in written[fi]})
             for fi, (b, p, _) in enumerate(base) for r in range(states)]
    det = np.zeros(len(lanes), dtype=bool)
    for c in stims:
        for i in range(0, len(lanes), 1000):
            res, *_ = pu.run(c.name, lanes[i:i + 1000])
            det[i:i + 1000] |= (res[1:len(lanes[i:i + 1000]) + 1] & 1).astype(bool)
    every = det.reshape(-1, states).all(axis=1) if faults else np.zeros(0, dtype=bool)
    by = defaultdict(lambda: [0, 0])
    for f, d in zip(faults, every):
        typ = re.sub(r"Tile_X\d+Y\d+_", "", f["path"].split(".")[0]) if "." in f["path"] else "top"
        by[typ][0] += 1
        by[typ][1] += int(d)
    from fabtest import synth
    atomic_write_text(run / "clock.json", json.dumps({
        "faults": len(faults), "detected": int(every.sum()), "states": states, "configs": len(stims), "start": start,
        "configs_sha": hashlib.sha1((run / "configs.json").read_bytes()).hexdigest(),
        "netlist": synth.netlist_key(work), "kernel": fastsim.kernel_key(), **_stim_inputs(spec),
        "by_tile": {k: v for k, v in sorted(by.items())},
        "missed": [f["path"] + f":{f['polarity']}" for f, d in zip(faults, every) if not d]}, indent=0))
    L = [f"fabtest clockcheck: {len(faults)} clock-network faults, {int(every.sum())} detected in every one of "
         f"{states} random power-up states by {len(stims)} configs ({time.time() - t0:.0f} s)"]
    L += [f"  {k:20s} {v[1]:4d} of {v[0]}" for k, v in sorted(by.items(), key=lambda kv: -kv[1][0])]
    return "\n".join(L) + "\n"


def _stim_inputs(spec) -> dict:
    """What the stimuli of a check (clock.json, powerup.json) depend on besides the configs."""
    from fabtest.sim import stimuli
    return {"vectors": spec.cfg["vectors"]["random"], "stim": stimuli.code_key()}


def _sample_id(meta: dict) -> dict:
    return {k: meta.get(k) for k in ("seed", "n", "states")}


def _check_holds(spec, run: Path, m: dict, meta: dict) -> bool:
    """clock.json or powerup.json (m) is of the run as it is (a key an older fabtest did not write
    is not compared)."""
    from fabtest import synth
    from fabtest.sim.fastsim import fastsim
    w = work_of(run)
    now = {**_stim_inputs(spec), "of": _sample_id(meta)}
    return (m.get("configs_sha") == hashlib.sha1((run / "configs.json").read_bytes()).hexdigest()
            and (w is None or synth.netlist_ok(w, m.get("netlist"))) and m.get("kernel") == fastsim.kernel_key()
            and all(m[k] == v for k, v in now.items() if k in m))


def opaque_bels(spec) -> list[str]:
    """BEL and macro modules modelled as X sources: "<module> in <type> xN (why)"."""
    from fabtest import bels
    from fabtest.bels import std
    count = Counter(t for _, t in spec.tiles())
    out = []
    for typ, k in sorted(bels.classify(spec).items()):
        mods = Counter(m for _, m, pl in k["plugins"] if pl == std.OPAQUE.name)
        forced = spec.d.get("opaque", ())
        out += [f"{m} in {typ} x{count[typ] * n} ({'fabtest.toml [bels] opaque' if m in forced else k['why'] or 'no plugin for the module'})"
                for m, n in sorted(mods.items()) if count[typ]]
    for m in spec.d["top"]["macros"]:
        if m["module"] in spec.d.get("opaque", ()) or not std.macro_for(m["module"]):
            out.append(f"macro {m['module']} {m['inst']}")
    return out


def report(spec, run: Path, prog=None) -> str:
    from fabtest import synth
    from fabtest.sim import stimuli
    prog = prog or stimuli.STEP
    step = prog.clocking == "step"   # else: without the results of the run's stuck-at program
    fdir = run / prog.dir
    rows = _rows(fdir)
    if not rows:
        raise SystemExit(f"fabtest report: no fault simulation results in {fdir} (run faultsim first)")
    cfgs = [c for c in rows[0] if c not in ("id", "path", "polarity")]
    meta = json.loads((fdir / "sample.json").read_text())
    tot, det = Counter(), Counter()
    for r in rows:
        k = part_of(spec, r["path"])
        d = any(r[c] == "D" for c in cfgs)
        for kk in (k, "all"):
            tot[kk] += 1
            det[kk] += d
    unt = _untestable_ids(work_of(run), run, rows, cfgs) if step else None
    utot = Counter()
    for r in rows if unt else ():
        if int(r["id"]) in unt:
            for kk in (part_of(spec, r["path"]), "all"):
                utot[kk] += 1
    every = len(rows) == meta["of"]
    L = [f"fabtest report: all {len(rows)} faults, {len(cfgs)} configs" if every else
         f"fabtest report: {len(rows)} of {meta['of']} faults sampled (seed {meta['seed']}), {len(cfgs)} configs"]
    if not step:
        how = "the clock at speed throughout, inputs and outputs too" if prog.clocking == "free" else \
            f"bursts of {', '.join(map(str, prog.burst))} clocks at speed, inputs held, outputs read after the burst"
        what = "transition faults (a net rises or falls one clock late)" if prog.faults == "transition" else "stuck-at faults"
        L.insert(0, f"{what}; {how}")
        if meta.get("left"):
            L.append("  not in the list: " + ", ".join(f"{v} faults on nets of the {k}" if k == "clock network" else
                                                        f"{v} on nets that {k} after the load"
                                                        for k, v in sorted(meta["left"].items())))
    if meta.get("drop"):   # coverage is the same; per-config columns hold first detections only
        L[0 if step else 1] += " (drop mode: a fault is not simulated after its first detection)"
    if meta.get("states"):
        L[0 if step else 1] += f"; detected: by three-valued simulation, or from each of {meta['states']} random power-up states"
    for k in sorted(tot, key=lambda k: (k != "all", -tot[k])):
        p = det[k] / tot[k]
        tail = ""
        if unt is not None:   # coverage of the faults not proven untestable
            tail = f"   {100 * det[k] / max(tot[k] - utot[k], 1):6.2f}% of testable ({utot[k]} untestable)"
        if every:   # every fault simulated: exact
            L.append(f"  {k:20s} {tot[k]:8d} faults:  {100 * p:6.2f}%{tail}")
            continue
        L.append(f"  {k:20s} {tot[k]:8d} sampled: {100 * p:6.2f}% +- {100 * pm95(det[k], tot[k]):.2f}{tail}")
    exc = spec.cfg.get("report", {}).get("exclude") or []
    if exc and work_of(run) is not None:   # [report] exclude: the memories out of the test scope
        from fabtest import memscope
        ex = memscope.excluded(spec, work_of(run), exc, {r["id"] for r in rows})
        keep = [r for r in rows if r["id"] not in ex]
        k = sum(any(r[c] == "D" for c in cfgs) for r in keep)
        p = k / max(len(keep), 1)
        left = Counter(ex.values())
        acc = f"{100 * p:6.2f}%" if every else f"{100 * p:6.2f}% +- {100 * pm95(k, len(keep)):.2f}"
        L.append(f"  {'fabric w/o memories':20s} {len(keep):8d} {'faults: ' if every else 'sampled:'} {acc}"
                 f"   (left out: {', '.join(f'{m} {n}' for m, n in sorted(left.items()))})")
    if len(rows) != meta["n"]:   # the chunks go by fault id: not a random part of the sample
        L.append(f"  INCOMPLETE: {len(rows)} of the {meta['n']} faults of the sample are simulated, and not a random "
                 "part of them: run fabtest sim again")
    why = outdated(spec, work_of(run), run, fdir)
    if why:
        L.append(f"  OUTDATED ({why}): run fabtest sim again")
    if unt is not None:
        L.append("  untestable: proven by SAT on the fault's tile (fabtest untestable)")
    left = json.loads((fdir / "configs.json").read_text()).get("left_out", []) if (fdir / "configs.json").exists() else []
    if left:
        L.append(f"  configs left out (fault-free check): {', '.join(left)}")
    ck = run / "clock.json"
    if step and ck.exists():
        m = json.loads(ck.read_text())
        if _check_holds(spec, run, m, meta):
            L.append(f"  clock network: {m['detected']} of {m['faults']} faults detected in every one of "
                     f"{m['states']} random power-up states ({m['configs']} configs; fabtest clockcheck)")
    pj = run / "powerup.json"
    if step and pj.exists():   # fabtest powerup, when it belongs to this run as it is
        m = json.loads(pj.read_text())
        if _check_holds(spec, run, m, meta):
            d = m["verdicts"].get("detected", 0)
            L.append(f"  power-up check: {d} of {m['sample']} sampled X-only faults (of {m['x_only']}) detected "
                     f"for every power-up state: estimated {100 * m['estimated_coverage']:.2f}% "
                     f"(fabtest powerup)")
    op = opaque_bels(spec)
    if op:
        L.append("  opaque, outputs X and faults not tested: " + ", ".join(op))
    text = "\n".join(L) + "\n"
    atomic_write_text((run if step else fdir) / "report.txt", text)
    return text


def powerup(spec, work: Path, run: Path, sample: int = 400, seed: int = 2, max_u: int = 10,
            jobs: int = 4) -> str:
    """X-only faults of the run (P in some config, D in none): a seeded sample of them through
    the power-up check (sim/fastsim/powerup.py). A fault detected for every power-up state of
    the elements the test never writes counts as detected; faults whose undecided set U is
    larger than max_u are not decided (RegFile memory never written: U in the thousands)."""
    import gc
    from fabtest.sim.fastsim import fastsim, powerup as pu_mod
    fdir = run / "faultsim"
    rows = _rows(fdir)
    if not rows:
        raise SystemExit("fabtest powerup: no fault simulation results (run faultsim first)")
    _same_netlist(work, fdir, "powerup")
    cfgs = [c for c in rows[0] if c not in ("id", "path", "polarity")]
    xo = [r for r in rows if "D" not in {r[c] for c in cfgs} and "P" in {r[c] for c in cfgs}]
    n, det = len(rows), sum(any(r[c] == "D" for c in cfgs) for r in rows)
    pick = sorted(random.Random(seed).sample(range(len(xo)), min(sample, len(xo))))
    want = {xo[j]["id"] for j in pick}
    faults = {f["id"]: f for f in csv.DictReader((work / "synth" / "faults.csv").open()) if f["id"] in want}
    fl = [faults[xo[j]["id"]] for j in pick]
    p_cfgs = {k: [c for c in cfgs if xo[j][c] == "P"] for k, j in enumerate(pick)}
    netlist = netlist_of(work, run)
    nl = fastsim.Netlist("fabtest", netlist)   # first: the JSON parse is the memory peak
    gc.collect()
    stims = {st.name: st for st in _stims(spec, run / "configs.json", jobs=jobs)}
    stims = [stims[c] for c in cfgs]
    t0 = time.time()
    pu = pu_mod.PowerUp(nl, stims, netlist, limit_factor=200)
    v = pu.decide(fl, p_cfgs, jobs=jobs, max_u=max_u, leave_x=True) if fl else {}
    from collections import Counter as _C
    cnt = _C(r["verdict"] for r in v.values())
    p = cnt["detected"] / len(fl) if fl else 0.0
    ci = pm95(cnt["detected"], len(fl))
    from fabtest import synth
    atomic_write_text(run / "powerup.json", json.dumps(
        {"sample": len(fl), "x_only": len(xo), "faults": n, "detected_strict": det, "verdicts": dict(cnt),
         "estimated_coverage": (det + p * len(xo)) / n if n else 0.0,
         "configs_sha": hashlib.sha1((run / "configs.json").read_bytes()).hexdigest(),
         "netlist": synth.netlist_key(work), "kernel": fastsim.kernel_key(), **_stim_inputs(spec),
         "of": _sample_id(json.loads((fdir / "sample.json").read_text())),
         "faults_decided": [{"id": fl[k]["id"], "path": fl[k]["path"], "polarity": fl[k]["polarity"], **r}
                            for k, r in v.items()]}, indent=0))
    return (f"fabtest powerup: {len(fl)} of {len(xo)} X-only faults sampled, {dict(cnt)}, {time.time() - t0:.0f} s\n"
            f"  detected for every power-up state: {100 * p:.1f}% +- {100 * ci:.1f} of the X-only faults; "
            f"estimated coverage {100 * (det + p * len(xo)) / n:.2f}% (strict {100 * det / n:.2f}%)\n")


def suite_passes(suite: dict, n_configs: int | None) -> list:
    """The suite's passes, cut to n_configs in all (--configs)."""
    if not n_configs:
        return suite["passes"]
    out, left = [], n_configs
    for p in suite["passes"]:
        if left <= 0:
            break
        out.append({**p, "configs": min(p["configs"], left)})
        left -= out[-1]["configs"]
    if left > 0:   # more than the suite has: the last pass routes the rest
        out[-1]["configs"] += left
    return out


def router_key() -> str:
    """What routing depends on in the code: the router, its native part, the fabric models
    and the routing environment flags (part of the run recipe: a router change re-routes)."""
    from fabtest.patterns.config import fab_router as fr
    src = Path(__file__).resolve().parent
    h = hashlib.sha1(f"bidir={fr.BIDIR}".encode())
    for f in sorted([*(src / "patterns" / "config").glob("*.py"), *(src / "native").glob("*.[ch]pp"),
                     *(src / "native").glob("*.py"), *(src / "model").glob("*.py")]):
        h.update(f.name.encode())
        h.update(f.read_bytes())
    return h.hexdigest()[:16]


def _pass_route_opts(p: dict) -> dict:
    """route()'s options of a suite pass (config.suite)."""
    return {"sr_pulse": bool(p.get("sr_pulse")), "mem_init": bool(p.get("mem_init")), "opts": p.get("opts")}


def tail_seed_check(passes: list, seed: int, sample: int) -> None:
    """A suite's tail steps build configs on their own fault sample: the report's sample must
    be another, or the coverage counts the faults the configs were chosen for."""
    for p in passes:
        t = p.get("tail")
        if t and (t["seed"] == seed or not sample):
            raise SystemExit(f"fabtest run: the suite's tail step builds configs on the fault sample of seed "
                             f"{t['seed']}; the report needs another sample (now seed {seed}, "
                             f"{sample or 'every fault'}): change the seed in the suite or in fabtest.toml "
                             "[faultsim], or --sample N")


def route_suite(spec, run: Path, passes: list, force: bool = False, work: Path | None = None,
                jobs: int = 4) -> Path:
    """Every pass of a suite, each on top of the passes before it; configs.json then gets
    the recipe (passes, route caps, spec, router code), so `fabtest run` can tell it is
    complete. route_pending.json marks routing that `fabtest run` started: configs.json
    without a recipe is then an interrupted run: routing goes on from its last checkpoint
    (route_state.json), or, without one, starts again (the partial set kept as
    configs.partial.json). Other configs (another recipe, or made by fabtest route,
    --configs-from or compact) are refused; force: moved to configs.<time>.json. A suite
    with a tail step is built in stages (_route_stages; work and jobs for its fault sims)."""
    from fabtest import config
    out = run / "configs.json"
    pending = run / "route_pending.json"
    recipe = {"passes": passes, "route": spec.cfg["route"], "spec": config.sha(spec.d),
              "router": router_key()}
    start, left = 0, 0   # passes already routed; configs left in the last of them
    if out.exists():
        d = json.loads(out.read_text())
        if d.get("recipe") == recipe:
            print(f"fabtest route: {out} is up to date")
            return out
        interrupted = d.get("recipe") is None and pending.exists() and json.loads(pending.read_text()) == recipe
        st, done = _route_state(run), d.get("passes") or []
        if interrupted and st is not None and 0 < len(done) <= len(passes) and \
                all(e.get("chains") == p["chains"] for e, p in zip(done, passes)):
            # the search state of the last checkpoint: go on as the run would have (R4, 1.7)
            start = len(done)
            left = 0 if st.get("pass_done") else max(0, passes[start - 1]["configs"] - done[-1]["configs"])
            print(f"fabtest route: {out} is an interrupted fabtest run: going on after its "
                  f"{len(d['configs'])} configs (pass {start} of {len(passes)})")
        elif interrupted:
            print(f"fabtest route: {out} is incomplete (an interrupted fabtest run), routing again; "
                  f"the partial set is kept as configs.partial.json")
            out.replace(run / "configs.partial.json")
        elif not force:
            what = ("configs of another recipe" if d.get("recipe") is not None else
                    "configs that fabtest run did not route (fabtest route, --configs-from or compact)")
            raise SystemExit(f"fabtest run: {run} holds {what}: use another --run, or --force to set them aside")
        else:
            dest = run / f"configs.{time.strftime('%Y%m%d-%H%M%S')}.json"
            out.replace(dest)
            print(f"fabtest route: the run's configs moved to {dest} (--force)")
    if any("tail" in p for p in passes):
        return _route_stages(spec, run, passes, recipe, work or work_of(run), jobs, force)
    atomic_write_json(pending, recipe)
    ff = model(spec)
    if left:
        route(spec, run, left, passes[start - 1]["chains"], extend=True, ff=ff, resume=True,
              **_pass_route_opts(passes[start - 1]))
    for i in range(start, len(passes)):
        route(spec, run, passes[i]["configs"], passes[i]["chains"], extend=i > 0, ff=ff,
              **_pass_route_opts(passes[i]))
    d = json.loads(out.read_text())
    d["recipe"] = recipe
    atomic_write_text(out, json.dumps(d, indent=0))
    pending.unlink(missing_ok=True)
    return out


def _route_stages(spec, run: Path, passes: list, recipe: dict, work: Path, jobs: int, force: bool = False) -> Path:
    """route_suite for a suite with tail steps, in stages run/suite/<k>, as the commands one
    by one: stage 0 the route passes before the first tail step (route_suite), a tail step
    a drop-mode fault simulation of the stage before on the step's own sample and fabtest
    tail into its stage, route passes after a tail step a copy of the stage before extended
    by them (no search state: route --extend on a tail run). stages.json: the recipe and the
    stages done. On a restart the stages done are kept, an interrupted one goes on (stage 0
    as route_suite, a tail by its rounds and chunks) or, for route passes after a tail,
    starts again. Stages of another recipe are refused (force: moved to suite.<time>).
    run/configs.json: the last stage's, with the recipe."""
    from fabtest.patterns.config import tail as tl
    if work is None:
        raise SystemExit(f"fabtest run: no work dir for {run} (work.json)")
    b = run / "suite"
    sf = b / "stages.json"
    st = json.loads(sf.read_text()) if sf.exists() else {}
    if st.get("recipe") != recipe:
        if b.exists() and any(b.iterdir()):
            if not force:
                raise SystemExit(f"fabtest run: {b} holds the stages of another recipe: use another --run, "
                                 "or --force to set them aside")
            dest = run / f"suite.{time.strftime('%Y%m%d-%H%M%S')}"
            b.replace(dest)
            print(f"fabtest route: the stages of another recipe moved to {dest} (--force)")
        st = {"recipe": recipe, "done": 0}
        b.mkdir(parents=True, exist_ok=True)
        atomic_write_json(sf, st)
    groups: list[list] = []   # runs of route passes, and each tail step on its own
    for p in passes:
        if "tail" not in p and groups and "tail" not in groups[-1][-1]:
            groups[-1].append(p)
        else:
            groups.append([p])
    fs = spec.cfg["faultsim"]
    ff = model(spec)
    for k, g in enumerate(groups):
        d, prev = b / str(k), b / str(k - 1)
        if k < st["done"]:
            continue
        if "tail" in g[0]:
            t = g[0]["tail"]
            print(f"fabtest run: stage {k}: tail ({t['mode']}, {g[0]['configs']} configs) on the fault sample "
                  f"of seed {t['seed']} ({t['sample']} faults)", flush=True)
            faultsim(spec, work, prev, t["sample"], t["seed"], fs["chunk"], jobs, force=True, drop=True)
            if d.exists() and not (d / "tail.json").exists():
                shutil.rmtree(d)   # a tail stopped before its first record: fabtest tail would refuse it
            n = len(json.loads((prev / "configs.json").read_text())["configs"])
            tl.tail(spec, work, prev, n + g[0]["configs"], t["round"], t["mode"], tuple(t["kinds"]), jobs=jobs,
                    name=d.name, solver=t["solver"])
        else:
            if k and d.exists():
                shutil.rmtree(d)   # route passes after a tail, interrupted: from their start
            d.mkdir(parents=True, exist_ok=True)
            atomic_write_json(d / "work.json", {"work": str(Path(work).resolve())})
            if k == 0:
                route_suite(spec, d, g, work=work, jobs=jobs)
            else:
                shutil.copy(prev / "configs.json", d / "configs.json")
                for p in g:
                    route(spec, d, p["configs"], p["chains"], extend=True, ff=ff, **_pass_route_opts(p))
        st["done"] = k + 1
        atomic_write_json(sf, st)
    data = json.loads((b / str(len(groups) - 1) / "configs.json").read_text())
    data["recipe"] = recipe
    out = run / "configs.json"
    atomic_write_text(out, json.dumps(data, indent=0))
    return out


def run_all(proj: Path, suite_name: str = "default", run_name: str | None = None, n_configs: int | None = None,
            sample: int | None = None, jobs: int | None = None, do_export: bool = True,
            work: Path | None = None, do_cfgtest: bool = False, force: bool = False,
            full_sim: bool = False, seed: int | None = None) -> Path:
    """fabtest run: init, synth, route (the suite), faultsim, report, export; a step whose
    inputs did not change is skipped, so a second run (or one after a crash) only does
    what is left. A run that holds other configs or another fault sample is refused
    (force: they are moved aside). The fault simulation is in drop mode (the coverage is that
    of a full one) unless full_sim, or unless the run holds a full one already."""
    from fabtest import config, export, project, spec as specmod, synth
    t0 = time.time()
    su = config.suite(suite_name)
    w = project.init(proj, work)
    s = specmod.load(w)
    fs = s.cfg["faultsim"]
    sample = fs["sample"] if sample is None else sample
    seed = fs["seed"] if seed is None else seed
    jobs = jobs or fs["jobs"]
    passes = suite_passes(su, n_configs)
    tail_seed_check(passes, seed, sample)
    run = run_dir(w, run_name or (su["name"] + (f"-{n_configs}" if n_configs else "")), create=True)
    print(f"fabtest run: suite {su['name']} ({sum(p['configs'] for p in passes)} configs), sample "
          f"{sample or 'all'}, run {run}", flush=True)
    synth.build(s, w, jobs)
    route_suite(s, run, passes, force, work=w, jobs=jobs)
    drop = not full_sim and (is_drop(run / "faultsim") or not (run / "faultsim" / "sample.json").exists())
    faultsim(s, w, run, sample, seed, fs["chunk"], jobs, force, drop=drop)
    print(report(s, run), end="")
    if do_export:   # with --cfgtest also the port test
        if export.up_to_date(run, ports=do_cfgtest, work=w):
            print(f"fabtest export: {run / 'export'} is up to date")
        else:
            export.export(s, w, run, ports=do_cfgtest)
    if do_cfgtest:
        from fabtest import cfgtest
        if cfgtest.up_to_date(w, run):
            print(f"fabtest cfgtest: {run / 'cfgtest'} is up to date")
        else:
            print(cfgtest.run(s, w, run, None, jobs), end="")
    print(f"fabtest run: done in {time.time() - t0:.0f} s -> {run}")
    return run
