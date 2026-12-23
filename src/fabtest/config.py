"""fabtest.toml (per-fabric settings) and suite files (routing recipes).

<FABulous project>/fabtest.toml, optional; copied by `fabtest init` into the work dir:

  [route]
  max_pop = 3000          # Dijkstra exploration per route (default: scaled by tile count)
  max_reach = 10000       # incremental loop check (exact check once per config)
  loop_max_moves = 20000  # mux moves to break the loops of a config
  bram_max_pop = 60000    # routes from the pads to a BlockRAM column
  back_max_pop = 4000     # backward routes from a mux input to a pad-driven signal
  const_radius = 2        # a pinned pin takes an existing constant this many tiles away
  [faultsim]
  sample = 2000           # 0: every fault
  seed = 1
  chunk = 2000
  jobs = 8                # threads / worker processes (default: 8, the CPU count if lower)
  [transition]            # fabtest sim --model transition
  clocking = "burst"      # burst: clocks at speed with the inputs held; free: the clock runs at speed
  burst = "2,3"           # clocks per burst, in turn over the vectors
  [bels]
  opaque = []             # BEL or macro modules modelled as X sources (not tested)
  [vectors]
  random = 54             # random vectors per config, after the 2 x log2(pads) counting ones
                          # (vectors cost ~1 clock each, a config load thousands);
                          # the environment's FABTEST_VECTORS_RANDOM=<n> overrides it
  [report]
  exclude = []            # modules out of the test scope, e.g. ["BlockRAM_1KB", "RegFile_32x4"]:
                          # fabtest report adds a "fabric w/o memories" line (fabtest.memscope)
  [paths]
  root = ""               # where work dirs and runs go (fabtest.settings; usually in the user file)
  [defaults]
  suite = ""              # fabtest run and fabtest route without --suite

The route caps default to the demo's values, scaled up by tile count (a fabric with
more tiles than the demo's 158 gets proportionally larger caps; smaller ones keep the
demo values).

Suite files (src/fabtest/suites/<name>.toml, or a path): routing passes, each routed on
top of the configs of the passes before it:

  name = "demo"
  sr_pulse = false        # optional, for every route pass: route --sr-pulse
  mem_init = false        # route --mem-init
  [opts]                  # route --opt KEY=VAL (integers)
  [[pass]]
  configs = 96
  chains = 2
  [pass.opts]             # optional: this pass's options over [opts] (e.g. en = 1)

A pass with `tail` is a tail step (fabtest tail): `configs` more configs in rounds, built on
a drop-mode fault simulation of its own sample, which must not be the report's
(pipeline.tail_seed_check):

  [[pass]]
  configs = 24
  tail = "pack"           # router, pack or auto
  round = 8
  kinds = ["mux", "carry"]
  solver = "greedy"       # cpsat, greedy or hint
  sample = 10000
  seed = 3
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import sys
import tomllib
from pathlib import Path

DEMO_TILES = 158
DEFAULTS = {
    "route": {"max_pop": 3000, "max_reach": 10000, "loop_max_moves": 20000,
              "bram_max_pop": 60000, "back_max_pop": 4000, "const_radius": 2},
    "faultsim": {"sample": 2000, "seed": 1, "chunk": 2000, "jobs": min(8, os.cpu_count() or 4)},
    "transition": {"clocking": "burst", "burst": "2,3"},
    "bels": {"opaque": []},
    "vectors": {"random": 54},
    "report": {"exclude": []},
}
# read by fabtest.settings, not part of a work dir's settings; also in the user file
FRONT = {"paths": {"root": ""}, "defaults": {"suite": ""},
         "tools": {"fabulous_python": "", "bit_gen": "", "autombist": "", "yosys": ""}}
SCALED = ("max_pop", "max_reach", "loop_max_moves", "bram_max_pop", "back_max_pop")
SUITES = Path(__file__).resolve().parent / "suites"
NAME = "fabtest.toml"


def _read(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as e:
        raise SystemExit(f"fabtest: {path}: {e}")


def _merge(base: dict, over: dict, where: str) -> dict:
    out = copy.deepcopy(base)
    for sec, vals in over.items():
        if sec not in out or not isinstance(vals, dict):
            raise SystemExit(f"fabtest: {where}: unknown section [{sec}] (known: {', '.join(out)})")
        for k, v in vals.items():
            if k not in out[sec]:
                raise SystemExit(f"fabtest: {where}: unknown key {sec}.{k} (known: {', '.join(out[sec])})")
            if type(v) is not type(out[sec][k]):
                raise SystemExit(f"fabtest: {where}: {sec}.{k} must be {type(out[sec][k]).__name__}")
            out[sec][k] = v
    return out


def checked(path: Path) -> dict:
    """A settings file (a project's fabtest.toml or the user file) as it is, after the check
    of its sections, keys and types."""
    d = _read(Path(path))
    _merge({**DEFAULTS, **FRONT}, d, str(path))
    return d


def load(work: Path, n_tiles: int | None = None) -> dict:
    """Settings of a work dir: defaults (route caps scaled by n_tiles), then the user file
    (fabtest.settings), then <work>/project/fabtest.toml (the copy `fabtest init` made; a
    warning when the project's own file changed since), then the environment's
    FABTEST_<SECTION>_<KEY> for the integer and string keys (e.g. FABTEST_FAULTSIM_SAMPLE,
    FABTEST_VECTORS_RANDOM: experiments without a work-dir copy; sample.json keeps the
    vectors). "_origin": {"section.key": where a value other than the default came from}."""
    from fabtest import settings
    d = {**copy.deepcopy(DEFAULTS), **copy.deepcopy(FRONT)}
    if n_tiles and n_tiles > DEMO_TILES:
        for k in SCALED:
            d["route"][k] = int(round(d["route"][k] * n_tiles / DEMO_TILES))
    origin = {}
    f = Path(work) / "project" / NAME
    _check_source(Path(work))
    for src in (settings.user_file(), f):
        if src.is_file():
            over = _read(src)
            d = _merge(d, over, str(src))
            origin.update({f"{s}.{k}": str(src) for s, v in over.items() for k in v})
    for sec in DEFAULTS:
        for k, v in d[sec].items():
            name = f"FABTEST_{sec}_{k}".upper()
            env = os.environ.get(name, "")
            if not env or type(v) not in (int, str):
                continue
            try:
                d[sec][k] = type(v)(env)
            except ValueError:
                raise SystemExit(f"fabtest: {name}={env!r} is not an integer")
            origin[f"{sec}.{k}"] = f"env {name}"
    for sec in FRONT:
        del d[sec]
    d["_origin"] = origin
    return d


_WARNED: set = set()


def _check_source(work: Path) -> None:
    """The project's fabtest.toml, when it changed since `fabtest init`, replaces the work
    dir's copy (said once per work dir): every step, not only `fabtest run`, uses the
    project's settings (REVIEW: settings read from a stale copy)."""
    try:
        proj = Path(json.loads((work / "source.json").read_text())["project"])
    except (OSError, ValueError, KeyError):
        return
    if not proj.is_dir() or file_hash(proj) == file_hash(work / "project"):
        return
    src, dst = proj / NAME, Path(work) / "project" / NAME
    if src.exists():
        _read(src)   # a broken file stops here, before it replaces the copy
        from fabtest.util import atomic_write_text
        atomic_write_text(dst, src.read_text())
    else:
        dst.unlink(missing_ok=True)
    if str(work) not in _WARNED:
        _WARNED.add(str(work))
        print(f"fabtest: {src} changed since `fabtest init`: the work dir takes the new settings", file=sys.stderr)


def file_hash(proj: Path) -> str:
    """Hash of the project's fabtest.toml ("" when there is none)."""
    f = Path(proj) / NAME
    return hashlib.sha1(f.read_bytes()).hexdigest() if f.exists() else ""


def suite(name: str) -> dict:
    """A suite by name (src/fabtest/suites/<name>.toml) or by the path of a suite file
    (a directory of the same name, e.g. a FABulous project called demo, is not one)."""
    p = Path(name)
    if not p.is_file():
        p = SUITES / f"{name}.toml"
    if not p.is_file():
        known = ", ".join(sorted(q.stem for q in SUITES.glob("*.toml")))
        raise SystemExit(f"fabtest: no suite {name} (known: {known}, or the path of a .toml file)")
    d = _read(p)
    bad = set(d) - {"name", "sr_pulse", "mem_init", "opts", "pass"}
    if bad:
        raise SystemExit(f"fabtest: {p}: unknown key {', '.join(sorted(bad))} "
                         "(known: name, sr_pulse, mem_init, opts, pass)")
    passes = d.get("pass") or []
    if not passes:
        raise SystemExit(f"fabtest: {p}: no [[pass]]")
    ropt = {}   # the route options of every route pass (only those set: a plain suite's recipe is unchanged)
    for k in ("sr_pulse", "mem_init"):
        if type(d.get(k, False)) is not bool:
            raise SystemExit(f"fabtest: {p}: {k} must be true or false")
        if d.get(k):
            ropt[k] = 1
    opts = d.get("opts", {})
    if not isinstance(opts, dict) or any(type(v) is not int for v in opts.values()):
        raise SystemExit(f"fabtest: {p}: [opts]: integer values only (as route --opt KEY=VAL)")
    if opts:
        ropt["opts"] = dict(opts)
    out = []
    for i, ps in enumerate(passes):
        if "tail" in ps:
            if i == 0:
                raise SystemExit(f"fabtest: {p}: pass 0: a tail step needs configs before it")
            out.append(_tail_pass(p, i, ps))
            continue
        extra = set(ps) - {"configs", "chains", "opts"}
        chains = ps.get("chains", 2)
        if extra or type(ps.get("configs")) is not int or ps["configs"] < 1 or \
                type(chains) is not int or chains < 1:
            raise SystemExit(f"fabtest: {p}: pass {i}: configs, chains (ints >= 1) and opts only, or a tail step")
        po = ps.get("opts", {})
        if not isinstance(po, dict) or any(type(v) is not int for v in po.values()):
            raise SystemExit(f"fabtest: {p}: pass {i}: [pass.opts]: integer values only")
        q = copy.deepcopy(ropt)
        if po:   # the pass's own options over the suite's [opts]
            q["opts"] = {**q.get("opts", {}), **po}
        out.append({"configs": ps["configs"], "chains": chains, **q})
    return {"name": d.get("name", p.stem), "passes": out, "route": ropt}


TAIL = {"tail": "router", "round": 8, "kinds": ["mux", "carry", "ensr"], "solver": "greedy",
        "sample": 10000, "seed": 3}   # a tail step's keys and defaults (fabtest tail's, and its sample)


def _tail_pass(p: Path, i: int, ps: dict) -> dict:
    """A suite's tail step: {"configs": N, "tail": {"mode", "round", "kinds", "solver", "sample", "seed"}}."""
    t = {**TAIL, **ps}
    ok = (not set(ps) - set(TAIL) - {"configs"} and type(ps.get("configs")) is int and ps["configs"] >= 1
          and t["tail"] in ("router", "pack", "auto") and type(t["round"]) is int and t["round"] >= 1
          and isinstance(t["kinds"], list) and t["kinds"] and set(t["kinds"]) <= {"mux", "carry", "ensr"}
          and t["solver"] in ("cpsat", "greedy", "hint") and type(t["sample"]) is int and t["sample"] >= 1
          and type(t["seed"]) is int)
    if not ok:
        raise SystemExit(f"fabtest: {p}: pass {i}: a tail step takes configs (>= 1), tail (router, pack, auto), "
                         "round, kinds (mux, carry, ensr), solver (cpsat, greedy, hint), sample and seed")
    return {"configs": ps["configs"], "tail": {"mode": t["tail"], "round": t["round"], "kinds": list(t["kinds"]),
                                               "solver": t["solver"], "sample": t["sample"], "seed": t["seed"]}}


def sha(obj) -> str:
    return hashlib.sha1(json.dumps(obj, sort_keys=True).encode()).hexdigest()
