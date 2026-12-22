"""fabtest command line (run, init, info, synth, route, faultsim, report, powerup, untestable,
compact, pack, clockcheck, export, cfgtest, bitgen-check, xreport, memtest).

  python3 -m fabtest run <FABulous project> [--suite default] [--run NAME] [--configs N]
                         [--sample N] [--jobs N] [--no-export] [--cfgtest] [--work DIR] [--force]
  python3 -m fabtest init <FABulous project> [--work DIR] [--force]
  python3 -m fabtest info <work dir> [--bels]
  python3 -m fabtest synth <work dir> [--jobs 4]
  python3 -m fabtest route <work dir> [--run NAME] [--configs 24] [--chains 2] [--extend]
                           [--sr-pulse] [--mem-init] [--opt KEY[=VAL] ...]
  python3 -m fabtest faultsim <work dir> [--run NAME] [--configs-from JSON] [--sample 2000] [--jobs N] [--force]
                              [--drop]
  python3 -m fabtest report <work dir> [--run NAME]
  python3 -m fabtest powerup <work dir> [--run NAME] [--sample 400] [--max-u 10]
  python3 -m fabtest untestable <work dir> [--run NAME] [--jobs N]
  python3 -m fabtest clockcheck <work dir> [--run NAME] [--states 4] [--configs 8] [--from 0]
  python3 -m fabtest compact <work dir> [--run NAME] [--target 99 | --configs N] [--to NAME] [--by items]
      [--opt fgrade=1]
  python3 -m fabtest pack <work dir> [--run NAME] [--configs 8] [--types LUT4AB,DSP_top] [--to NAME] [--solver cpsat|greedy]
      [--kinds mux,carry,ensr] [--opt KEY[=VAL] ...]
  python3 -m fabtest gaps <work dir> [--run NAME] [--jobs 2] [--limit N]
  python3 -m fabtest tail <work dir> [--run NAME] --to N [--round 8] [--mode router|pack|auto] [--pick 1|3]
      [--kinds mux,carry,ensr] [--solver greedy|cpsat|hint] [--weights GAPS_JSON] [--opt KEY[=VAL] ...]
  python3 -m fabtest export <work dir> [--run NAME] [--configs-from JSON] [--only 0,1] [--canonical] [--port-test [--led]]
  python3 -m fabtest cfgtest <work dir> [--run NAME] [--configs-from JSON] [--only 0,1] [--jobs N] [--led] [--untestable]
  python3 -m fabtest doctor
  python3 -m fabtest status <work dir>
  python3 -m fabtest stil <work dir> [--run NAME] [--replay FF00,FF01]
  python3 -m fabtest bitgen-check <work dir> [--run NAME | --configs-from JSON] [--only 0,1,2,3]
  python3 -m fabtest xreport <work dir> [--run NAME] [--only 0,1] [--gates] [--json OUT]
  python3 -m fabtest memtest <work dir> [--run NAME] [--split] [--seed 1] [--inject N] [--ports] [--jobs N] [--force]

<work dir>: build/fabtest/<fabric> (fabtest init), or the FABulous project itself (its work
dir, made by init when needed); every run writes results/<fabric>/<run>/. Nothing a step made
is deleted without --force (run, faultsim): results whose inputs changed are moved aside.
"""
from __future__ import annotations

import argparse
import subprocess
from collections import Counter
from pathlib import Path


def _work(p: str) -> Path:
    """A work dir, or a FABulous project (its work dir, made by fabtest init when needed)."""
    w = Path(p)
    if (w / "spec.json").exists():
        return w
    if (w / "fabric.csv").exists():
        from fabtest import project
        return project.init(w)
    raise SystemExit(f"fabtest: {p} is neither a fabtest work dir (no spec.json) nor a FABulous project "
                     "(no fabric.csv); make the work dir with `fabtest init <FABulous project>`")


def _version() -> str:
    from fabtest import __version__
    from fabtest.paths import REPO
    try:
        sha = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True,
                             text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        sha = ""
    return f"fabtest {__version__}" + (f" (git {sha})" if sha else "")


class _Version(argparse.Action):
    def __init__(self, option_strings, dest, **kw):
        super().__init__(option_strings, dest, nargs=0, help="show the version and exit")

    def __call__(self, parser, namespace, values, option_string=None):
        print(_version())
        parser.exit()


def cmd_run(a) -> None:
    global _RUN
    from fabtest import pipeline
    _RUN = pipeline.run_all(Path(a.project), a.suite, a.run, a.configs, a.sample, a.jobs, not a.no_export,
                     Path(a.work) if a.work else None, a.cfgtest, a.force, a.full_sim)


def cmd_init(a) -> None:
    from fabtest import project
    project.init(Path(a.project), Path(a.work) if a.work else None, a.force)


def cmd_info(a) -> None:
    from fabtest import spec
    s = spec.load(_work(a.work))
    print(s.summary())
    for y, row in enumerate(s.grid):
        print(f"  Y{y:2d} " + " ".join(f"{(t or '.'):>14s}" for t in row))
    if a.bels:
        from fabtest import bels as belreg
        from fabtest.bels import std
        kinds = belreg.classify(s)
        count = Counter(t for _, t in s.tiles())
        for typ in sorted(count):
            k = kinds[typ]
            print(f"  {typ:16s} x{count[typ]:<3d} kind {k['kind']}" + (f" ({k['why']})" if k["why"] else ""))
            for (m, plug), n in sorted(Counter((m, pl) for _, m, pl in k["plugins"]).items()):
                print(f"      {m:40s} x{n}  {plug}")
        for m in s.d["top"]["macros"]:
            plug = None if m["module"] in s.d.get("opaque", ()) else std.macro_for(m["module"])
            print(f"  macro {m['module']} {m['inst']}: {plug.name if plug else 'opaque (X source)'}")


def cmd_synth(a) -> None:
    from fabtest import spec, synth
    w = _work(a.work)
    s = spec.load(w)
    synth.build(s, w, _jobs(a, s), a.force, a.netlist, a.cells)


_RUN: Path | None = None   # the run a command worked on: main() records it in run.json


def _record(run: Path, argv: list[str], t0: float, error: str | None) -> None:
    """Append this command to <run>/run.json: what was run, when, how long, with what."""
    import json
    import resource
    import sys
    import time
    from fabtest.util import atomic_write_json
    from fabtest import synth
    f = run / "run.json"
    rss = max(resource.getrusage(w).ru_maxrss for w in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN))   # KB
    try:
        hist = json.loads(f.read_text()) if f.exists() else []
    except ValueError:
        hist = []
    hist.append({"command": "fabtest " + " ".join(argv), "start": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t0)),
                 "seconds": round(time.time() - t0, 1), "max_rss_mb": rss // 1024, "result": error or "ok", "fabtest": _version(),
                 "python": sys.version.split()[0],
                 **({"yosys": synth._YOSYS_VERSION} if synth._YOSYS_VERSION else {})})
    if run.exists():
        atomic_write_json(f, hist)


def _run(a, w: Path, create: bool = False) -> Path:
    global _RUN
    from fabtest import pipeline
    run = pipeline.run_dir(w, a.run, create)
    _RUN = run
    if getattr(a, "configs_from", None):
        pipeline.use_configs(run, Path(a.configs_from))
    print(f"fabtest: run {run}")
    return run


def _jobs(a, s) -> int:
    """--jobs, else fabtest.toml [faultsim] jobs."""
    return a.jobs or s.cfg["faultsim"]["jobs"]


def _opts(items) -> dict:
    """--opt KEY[=VAL] (repeatable): {KEY: VAL}, VAL an int when it reads as one, else the
    string; a bare KEY is 1."""
    out = {}
    for s in items or ():
        k, eq, v = s.partition("=")
        k = k.strip()
        if not k:
            raise SystemExit(f"fabtest: --opt {s}: KEY or KEY=VAL")
        if not eq:
            out[k] = 1
            continue
        try:
            out[k] = int(v)
        except ValueError:
            out[k] = v
    return out


def cmd_route(a) -> None:
    from fabtest import pipeline, spec
    opts = _opts(a.opt)
    w = _work(a.work)
    pipeline.route(spec.load(w), _run(a, w, create=True), a.configs, a.chains, a.extend,
                   sr_pulse=a.sr_pulse, mem_init=a.mem_init, opts=opts,
                   inherit=not (a.sr_pulse or a.mem_init or opts))   # --extend: the last pass's


def cmd_faultsim(a) -> None:
    from fabtest import pipeline, spec
    w = _work(a.work)
    s = spec.load(w)
    run = _run(a, w, create=bool(a.configs_from))
    pipeline.use_configs(run, None)
    fs = s.cfg["faultsim"]
    pick = lambda v, k: fs[k] if v is None else v   # noqa: E731
    pipeline.faultsim(s, w, run, pick(a.sample, "sample"), pick(a.seed, "seed"), pick(a.chunk, "chunk"),
                      pick(a.jobs, "jobs"), a.force, drop=a.drop, states=a.states)
    print(pipeline.report(s, run), end="")


def cmd_report(a) -> None:
    from fabtest import pipeline, spec
    w = _work(a.work)
    print(pipeline.report(spec.load(w), _run(a, w)), end="")


def _only(x):
    """--only: config indices, e.g. 0,1 or 0-3,8."""
    if not x:
        return None
    out = []
    try:
        for part in x.split(","):
            lo, _, hi = part.strip().partition("-")
            out += list(range(int(lo), int(hi) + 1)) if hi else [int(lo)]
    except ValueError:
        raise SystemExit(f"fabtest: --only {x}: config indices, e.g. 0,1 or 0-3,8") from None
    return out


def cmd_powerup(a) -> None:
    from fabtest import pipeline, spec
    w = _work(a.work)
    s = spec.load(w)
    print(pipeline.powerup(s, w, _run(a, w), a.sample, a.seed, a.max_u, _jobs(a, s)), end="")


def cmd_untestable(a) -> None:
    from fabtest import pipeline, spec
    w = _work(a.work)
    s = spec.load(w)
    print(pipeline.untestable(s, w, _run(a, w), _jobs(a, s)), end="")


def cmd_clockcheck(a) -> None:
    from fabtest import pipeline, spec
    w = _work(a.work)
    print(pipeline.clockcheck(spec.load(w), w, _run(a, w), a.states, a.configs, start=a.start), end="")


def cmd_compact(a) -> None:
    from fabtest import pipeline, spec
    w = _work(a.work)
    s = spec.load(w)
    if a.by == "reverse":   # fabtest tail's reverse-order compaction
        from fabtest.patterns.config import tail
        tail.reverse_compact(s, w, _run(a, w), a.to, _jobs(a, s))
        return
    opts = _opts(a.opt)
    if set(opts) - {"fgrade"}:
        raise SystemExit(f"fabtest compact: --opt {', '.join(sorted(set(opts) - {'fgrade'}))}: only fgrade")
    fg = bool(opts.get("fgrade"))
    if fg and a.by != "items":
        raise SystemExit("fabtest compact: --opt fgrade needs --by items")
    pipeline.compact(s, w, _run(a, w), a.target, a.configs, a.to, a.by, _jobs(a, s), fgrade=fg, force=a.force)


def cmd_xreport(a) -> None:
    import json
    from fabtest import spec
    from fabtest.sim import xdiag
    w = _work(a.work)
    text, out = xdiag.xreport(spec.load(w), w, _run(a, w), _only(a.only), a.gates)
    print(text, end="")
    if a.json:
        Path(a.json).write_text(json.dumps(out, indent=1))


def cmd_pack(a) -> None:
    from fabtest import pipeline, spec
    opts = _opts(a.opt)
    w = _work(a.work)
    s = spec.load(w)
    pipeline.pack(s, w, _run(a, w), a.configs, a.to, a.time, a.types.split(",") if a.types else None, _jobs(a, s),
                  a.solver, tuple(k for k in a.kinds.split(",") if k), opts=opts, weights=a.weights, order=a.order,
                  force=a.force)


def cmd_tail(a) -> None:
    from fabtest import spec
    from fabtest.patterns.config import tail
    w = _work(a.work)
    s = spec.load(w)
    tail.tail(s, w, _run(a, w), a.to, a.round, a.mode, tuple(k for k in a.kinds.split(",") if k), a.pick,
              _jobs(a, s), a.name, a.solver, a.time, a.weights, a.order, _opts(a.opt), a.max_targets)


def cmd_gaps(a) -> None:
    from fabtest import spec
    from fabtest.sim import gaps
    w = _work(a.work)
    s = spec.load(w)
    print(gaps.gaps(s, w, _run(a, w), _jobs(a, s), a.limit), end="")


def cmd_export(a) -> None:
    from fabtest import export, pipeline, spec
    w = _work(a.work)
    run = _run(a, w, create=bool(a.configs_from))
    pipeline.use_configs(run, None)
    export.export(spec.load(w), w, run, _only(a.only), a.canonical, a.port_test, a.led)


def cmd_cfgtest(a) -> None:
    from fabtest import cfgtest, spec
    w = _work(a.work)
    s = spec.load(w)
    if a.build_only:
        cfgtest.build(s, w, a.force)
        return
    if a.force:
        cfgtest.build(s, w, True)
    from fabtest import pipeline
    run = _run(a, w, create=bool(a.configs_from))
    pipeline.use_configs(run, None)
    if not (a.untestable and cfgtest.up_to_date(w, run, _only(a.only), a.led)):
        print(cfgtest.run(s, w, run, _only(a.only), _jobs(a, s), a.led), end="")
    if a.untestable:
        print(cfgtest.untestable(s, w, run), end="")


def cmd_doctor(a) -> None:
    from fabtest import doctor
    text, ok = doctor.doctor()
    print(text, end="")
    if not ok:
        raise SystemExit(1)


def cmd_status(a) -> None:
    from fabtest import status
    print(status.status(_work(a.work)), end="")


def cmd_stil(a) -> None:
    from fabtest import spec
    from fabtest.export import stil
    w = _work(a.work)
    run = _run(a, w)
    print(stil.stil(spec.load(w), w, run, a.replay.split(",") if a.replay else None), end="")


def cmd_bitgen_check(a) -> None:
    import sys
    from fabtest import export, spec
    w = _work(a.work)
    from fabtest import pipeline
    cfg = Path(a.configs_from) if a.configs_from else pipeline.run_dir(w, a.run) / "configs.json"
    ok = export.bitgen_check(spec.load(w), w, cfg, _only(a.only) or [0, 1])
    print(f"fabtest bitgen-check: {'pass' if ok else 'FAIL'}")
    sys.exit(0 if ok else 1)


def cmd_memtest(a) -> None:
    from fabtest import memtest, spec
    if a.inject < 0:
        raise SystemExit(f"fabtest memtest: --inject {a.inject}: a number of faults per type")
    w = _work(a.work)
    s = spec.load(w)
    print(memtest.memtest(s, w, a.run, a.split, a.seed, a.inject, a.inject_seed, _jobs(a, s), a.force, a.ports), end="")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="fabtest")
    ap.add_argument("--version", action=_Version)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run", help="everything: init, synth, route, faultsim, report, export")
    p.add_argument("project", help="FABulous project (with the generated fabric RTL)")
    p.add_argument("--suite", default="default", help="suite name (src/fabtest/suites) or file")
    p.add_argument("--run", help="run name (default: the suite name)")
    p.add_argument("--configs", type=int, help="configs in all (default: the suite's)")
    p.add_argument("--sample", type=int, help="sampled faults, 0: every fault (default: fabtest.toml)")
    p.add_argument("--jobs", type=int, help="threads (default: fabtest.toml)")
    p.add_argument("--no-export", action="store_true")
    p.add_argument("--cfgtest", action="store_true", help="also the configuration-logic test")
    p.add_argument("--work", help="work dir (default: build/fabtest/<project>-<hash>)")
    p.add_argument("--force", action="store_true",
                   help="a run holding other configs or another fault sample: move them aside and redo")
    p.add_argument("--full-sim", action="store_true",
                   help="simulate every fault under every config (default: a fault is dropped once "
                        "detected; same coverage). For compact, and the best config order in export's plan")
    p = sub.add_parser("init", help="copy and parse a FABulous project")
    p.add_argument("project")
    p.add_argument("--work")
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("info", help="show what fabtest knows about a fabric")
    p.add_argument("work")
    p.add_argument("--bels", action="store_true")
    p = sub.add_parser("synth", help="gate-level netlist and fault list")
    p.add_argument("work")
    p.add_argument("--netlist", metavar="DIR", help="take the tiles from this hardened project (Tile/<T>/macro/"
                   "final_views/nl/<T>.nl.v, or DIR/<T>.nl.v), kept for later steps; 'rtl': back to the RTL")
    p.add_argument("--cells", type=Path, metavar="LIB", help="with --netlist: the PDK's liberty file (.lib)")
    p.add_argument("--jobs", type=int, help="yosys processes (default: fabtest.toml)")
    p.add_argument("--force", action="store_true", help="also when up to date")
    p = sub.add_parser("route", help="routed test configs (LUT chain backbone)")
    p.add_argument("work")
    p.add_argument("--configs", type=int, default=24)
    p.add_argument("--chains", type=int, help="chains per row (default 2; --extend: the last pass's)")
    p.add_argument("--extend", action="store_true",
                   help="add configs to the run's configs.json (without --sr-pulse / --mem-init / --opt: "
                        "the options of its last pass)")
    p.add_argument("--sr-pulse", action="store_true",
                   help="LUT flops' SR from a pad, 1 in the first vector only (rotated pad, reset tree)")
    p.add_argument("--mem-init", action="store_true",
                   help="with the SR pulse: BlockRAM words written in the first 8 vectors, the pulse after them")
    p.add_argument("--opt", action="append", metavar="KEY[=VAL]",
                   help="experiment option (repeatable; fab_router.OPTS), e.g. idx0=1152 (bias offset), cutfix")
    p.add_argument("--run", help="run name (default: a new timestamped run)")
    p = sub.add_parser("faultsim", help="sampled fault simulation, resumable in chunks")
    p.add_argument("work")
    p.add_argument("--sample", type=int, help="0: every fault (default: fabtest.toml, 2000)")
    p.add_argument("--seed", type=int)
    p.add_argument("--chunk", type=int)
    p.add_argument("--jobs", type=int)
    p.add_argument("--configs-from", help="a stored config set: copied into the run")
    p.add_argument("--run", help="run name (default: the latest run)")
    p.add_argument("--force", action="store_true",
                   help="the run holds another sample: move it to faultsim/stale/ and simulate this one")
    p.add_argument("--drop", action="store_true",
                   help="fault dropping: configs in order, each only on the faults no earlier config "
                        "detects (- in the chunks; faultsim/curve.json)")
    p.add_argument("--states", type=int, metavar="N",
                   help="also count a fault detected from every one of N random power-up states "
                        "(default: 8 on hardened tiles, else 0)")
    p = sub.add_parser("report", help="coverage from the fault simulation results")
    p.add_argument("work")
    p.add_argument("--run", help="run name (default: the latest run)")
    p = sub.add_parser("powerup", help="power-up check of the X-only faults of a run")
    p.add_argument("work")
    p.add_argument("--run", help="run name (default: the latest run)")
    p.add_argument("--sample", type=int, default=400)
    p.add_argument("--seed", type=int, default=2)
    p.add_argument("--max-u", type=int, default=10, help="largest undecided set enumerated")
    p.add_argument("--jobs", type=int, help="threads (default: fabtest.toml)")
    p = sub.add_parser("untestable", help="SAT proof of the undetected faults that no test can detect")
    p.add_argument("work")
    p.add_argument("--run", help="run name (default: the latest run)")
    p.add_argument("--jobs", type=int, help="processes (default: fabtest.toml)")
    p = sub.add_parser("clockcheck", help="clock-network faults under random power-up states")
    p.add_argument("work")
    p.add_argument("--run", help="run name (default: the latest run)")
    p.add_argument("--states", type=int, default=4, help="random power-up states per fault")
    p.add_argument("--configs", type=int, default=8, help="N of the run's configs (default: the first 8)")
    p.add_argument("--from", dest="start", type=int, default=0, help="the first config index (default 0)")
    p = sub.add_parser("compact", help="fewer configs: greedy set cover of the fault simulation")
    p.add_argument("work")
    p.add_argument("--run", help="run name (default: the latest run)")
    p.add_argument("--target", type=float, help="percent of what all configs detect (default 100)")
    p.add_argument("--configs", type=int, help="keep the N best configs instead")
    p.add_argument("--to", help="name of the new run (default: <run>_c<N>)")
    p.add_argument("--by", choices=("faults", "items", "reverse"), default="faults",
                   help="cover the run's fault simulation, or the router items of every config; reverse: "
                        "simulate the configs last to first with dropping, keep those with a first detection")
    p.add_argument("--opt", action="append", metavar="KEY[=VAL]",
                   help="fgrade=1 (with --by items): the items of the route --opt fgrade grade")
    p.add_argument("--jobs", type=int, help="processes (default: fabtest.toml)")
    p.add_argument("--force", action="store_true", help="replace an earlier compaction of the run")
    p = sub.add_parser("pack", help="more configs for the undetected faults: fault-targeted bin packing")
    p.add_argument("work")
    p.add_argument("--run", help="run name (default: the latest run)")
    p.add_argument("--configs", type=int, default=8, help="configs to add")
    p.add_argument("--to", help="name of the new run (default: <run>_p<N>)")
    p.add_argument("--types", help="only faults of these tile types, e.g. LUT4AB,DSP_top,DSP_bot")
    p.add_argument("--solver", choices=("cpsat", "greedy", "hint"), default="cpsat",
                   help="bin packing: CP-SAT (OR-Tools; greedy when not installed), greedy first fit, or "
                        "hint: greedy, then CP-SAT started from it (the better kept, min(jobs, 2) workers)")
    p.add_argument("--order", choices=("weight", "rarity"), default="weight",
                   help="greedy order: by weight, or rarity first (targets with fewer candidate backbones)")
    p.add_argument("--weights", help="a fabtest gaps JSON (run/gaps.json): fault weights over the codes that "
                                     "show each fault instead of all codes of its mux")
    p.add_argument("--time", type=float, default=300, help="CP-SAT time limit, seconds")
    p.add_argument("--kinds", default="mux",
                   help="target kinds: mux (switch-matrix codes), carry (LUTs with I0 from Ci), "
                        "ensr (non-constant EN / SR of the LUT flops), e.g. mux,carry,ensr")
    p.add_argument("--opt", action="append", metavar="KEY[=VAL]",
                   help="experiment option (repeatable; fab_router.OPTS), as fabtest route --opt")
    p.add_argument("--jobs", type=int, help="processes (default: fabtest.toml)")
    p.add_argument("--force", action="store_true", help="replace an earlier packing of the run")
    p = sub.add_parser("tail", help="more configs in rounds, each simulated with dropping before the next")
    p.add_argument("work")
    p.add_argument("--run", help="run name (default: the latest run); its fault simulation in drop mode")
    p.add_argument("--to", type=int, required=True, help="configs in all")
    p.add_argument("--round", type=int, default=8, help="configs per round")
    p.add_argument("--mode", choices=("router", "pack", "auto"), default="router")
    p.add_argument("--kinds", default="mux,carry,ensr", help="pack target kinds")
    p.add_argument("--pick", type=int, default=1, help="candidate rounds per round (bias offsets 1152 apart); "
                                                       "the one detecting most sampled faults is kept")
    p.add_argument("--name", help="the new run (default: <run>_<mode><to>)")
    p.add_argument("--solver", choices=("cpsat", "greedy", "hint"), default="greedy")
    p.add_argument("--time", type=float, default=120, help="CP-SAT time limit per round, seconds")
    p.add_argument("--order", choices=("weight", "rarity"), default="weight")
    p.add_argument("--weights", help="a fabtest gaps JSON for pack's fault weights")
    p.add_argument("--max-targets", type=int, default=1000, help="pack target codes per round")
    p.add_argument("--opt", action="append", metavar="KEY[=VAL]", help="as fabtest route --opt (e.g. reopen=2)")
    p.add_argument("--jobs", type=int, help="threads / processes (default: fabtest.toml)")
    p = sub.add_parser("gaps", help="why the undetected faults are missed: fault dictionary and classes")
    p.add_argument("work")
    p.add_argument("--run", help="run name (default: the latest run)")
    p.add_argument("--jobs", type=int, help="processes (default: fabtest.toml)")
    p.add_argument("--limit", type=int, help="only the first N undetected faults (a smoke)")
    p = sub.add_parser("export", help="bitstreams, vectors, Icarus testbench, plan, manifest")
    p.add_argument("work")
    p.add_argument("--configs-from", help="a stored config set: copied into the run")
    p.add_argument("--run", help="run name (default: the latest run)")
    p.add_argument("--only", help="config indices, e.g. 0,1 or 0-3")
    p.add_argument("--canonical", action="store_true", help="frames 0..F-1 (bit_gen order)")
    p.add_argument("--port-test", action="store_true", help="also the configuration-port test (bitbang, UART)")
    p.add_argument("--led", action="store_true", help="with --port-test: also the checksum and status LED test")
    p = sub.add_parser("cfgtest", help="configuration logic (ConfigFSM, frame registers, UART, bitbang)")
    p.add_argument("work")
    p.add_argument("--configs-from", help="a stored config set: copied into the run")
    p.add_argument("--run", help="run name (default: the latest run)")
    p.add_argument("--only", help="the configs loaded (default: the first two kept)")
    p.add_argument("--jobs", type=int)
    p.add_argument("--build-only", action="store_true", help="the netlist and fault list only")
    p.add_argument("--force", action="store_true", help="rebuild the netlist")
    p.add_argument("--led", action="store_true",
                   help="also the checksum and status LED (about 4.2 million clocks more)")
    p.add_argument("--untestable", action="store_true",
                   help="SAT proof of the missed faults (after the run; a run up to date is kept)")
    p = sub.add_parser("doctor", help="are the tools there that the steps need")
    p = sub.add_parser("status", help="what a work dir holds and the latest results of its runs")
    p.add_argument("work")
    p = sub.add_parser("stil", help="the export as an IEEE 1450 STIL test program")
    p.add_argument("--run", help="run name (default: the latest run)")
    p.add_argument("--replay", help="patterns to replay from the STIL file on the fabric RTL, e.g. FF00,FF01")
    p = sub.add_parser("bitgen-check", help="canonical .bin = FABulous bit_gen of the FASM")
    p.add_argument("work")
    p.add_argument("--configs-from", help="a config JSON (default: the run's configs)")
    p.add_argument("--run", help="run name (default: the latest run)")
    p.add_argument("--only", help="config indices (default 0,1)")
    p = sub.add_parser("xreport", help="X per pad output and vector of each config, and its source nets")
    p.add_argument("work")
    p.add_argument("--run", help="run name (default: the latest run)")
    p.add_argument("--only", help="config indices, e.g. 0,1 or 0-3")
    p.add_argument("--gates", action="store_true", help="also the gate-level fault-free run (model pessimism)")
    p.add_argument("--json", help="write the per-config entries to this file")
    p = sub.add_parser("memtest", help="BlockRAM test: a soft memory BIST in the fabric (autoMBIST, nextpnr)")
    p.add_argument("work")
    p.add_argument("--run", help="run name (default: memtest, or memtest_split)")
    p.add_argument("--split", action="store_true", help="one config per data pattern instead of one for all five")
    p.add_argument("--seed", type=int, default=1, help="nextpnr's placement seed")
    p.add_argument("--inject", type=int, default=0, metavar="N",
                   help="then N random storage faults per type, simulated on the BlockRAM RTL")
    p.add_argument("--inject-seed", type=int, default=1)
    p.add_argument("--ports", action="store_true",
                   help="then every stuck-at fault of the BlockRAMs' port logic, simulated on gates (needs fabtest synth)")
    p.add_argument("--jobs", type=int, help="fault simulations at a time (default: fabtest.toml)")
    p.add_argument("--force", action="store_true", help="build again (the earlier build moves to stale/)")
    a = ap.parse_args(argv)
    cmds = {   # one line per command
        "run": cmd_run,
        "init": cmd_init,
        "info": cmd_info,
        "synth": cmd_synth,
        "route": cmd_route,
        "faultsim": cmd_faultsim,
        "report": cmd_report,
        "powerup": cmd_powerup,
        "untestable": cmd_untestable,
        "compact": cmd_compact,
        "pack": cmd_pack,
        "clockcheck": cmd_clockcheck,
        "export": cmd_export,
        "cfgtest": cmd_cfgtest,
        "doctor": cmd_doctor,
        "status": cmd_status,
        "stil": cmd_stil,
        "bitgen-check": cmd_bitgen_check,
        "xreport": cmd_xreport,
        "gaps": cmd_gaps,
        "tail": cmd_tail,
        "memtest": cmd_memtest,
    }
    import sys
    import time
    t0, err = time.time(), None
    try:
        cmds[a.cmd](a)
    except SystemExit as e:
        err = None if e.code in (None, 0) else str(e.code)[:300]
        raise
    except BaseException as e:
        err = f"{type(e).__name__}: {e}"[:300]
        raise
    finally:
        if _RUN is not None:
            _record(_RUN, list(argv if argv is not None else sys.argv[1:]), t0, err)
