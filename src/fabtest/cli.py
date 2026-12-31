"""fabtest command line.

  cd <FABulous project>          (or -C DIR, or $FABTEST_DIR; a work dir or a run works too)
  fabtest run                    everything: init, synth, route, sim, report, export
  fabtest init | info | synth | status | config | doctor
  fabtest route [-r NAME] [--configs 24] [--suite NAME] [--extend] [--opt KEY=VAL,...]
  fabtest sim [-r NAME] [--sample N] [-s SEED] [--drop] [--from JSON]       (also: faultsim)
  fabtest report [x]             coverage; x: the X sources per pad and vector
  fabtest check power|clock|bitgen
  fabtest prove                  SAT proof of the undetected faults no test can detect
  fabtest compact | pack | tail | gaps      fewer / more configs (--as NAME: the new run)
  fabtest export [stil] | cfgtest | memtest
  fabtest use NAME               the fabric's current run
  fabtest shell [-f FILE]        Tcl session shell (fabtest -f FILE: run a script)

Set once (fabtest.settings; `fabtest config` shows each value and where it came from): the
data root ([paths] root in ~/.config/fabtest/config.toml, or $FABTEST_ROOT), the suite
([defaults] suite), the run (-r, $FABTEST_RUN, fabtest use). Results go to stdout, progress
to stderr (-q: none); --json: the result as JSON. Exit status: 0, 1 a failed step, 2 usage,
3 a precondition (no project here, no such run), 4 a missing tool.

The commands and options of fabtest 0.1 (a work dir as first argument, faultsim
--configs-from, compact / pack --to, tail --to N --name, powerup, clockcheck, bitgen-check,
xreport, stil, untestable) still work and say on stderr what replaces them. Nothing a step
made is deleted without --force: results whose inputs changed are moved aside.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

from fabtest.settings import Fail, Settings, warn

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


_RUN: Path | None = None   # the run a command worked on: main() records it in run.json


def _record(run: Path, argv: list[str], t0: float, error: str | None) -> None:
    """Append this command to <run>/run.json: what was run, when, how long, with what."""
    import json
    import resource
    import sys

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
        out = []
    if not out:   # not a list, or a range the wrong way round
        raise Fail(f"fabtest: --only {x}: config indices, e.g. 0,1 or 0-3,8", 2)
    return out


class _Old(argparse.Action):
    """An option of fabtest 0.1: works, and says what it is called now."""

    def __init__(self, option_strings, dest, new="", const=None, nargs=None, type=None, **kw):
        self.new = new
        super().__init__(option_strings, dest, nargs=nargs, const=const, type=type, default=argparse.SUPPRESS,
                         help=argparse.SUPPRESS)

    def __call__(self, parser, namespace, values, option_string=None):
        warn(f"{option_string} is now {self.new} (the old spelling goes with fabtest 0.3)")
        setattr(namespace, self.dest, self.const if self.nargs == 0 else values)


def _work(p: str) -> Path:
    """The work dir of a directory: a FABulous project (made by fabtest init when needed), a
    work dir or a run."""
    return Settings(start=p).work()


def _jobs(a, st, s) -> int:
    """-j, set_db jobs / $FABTEST_JOBS, else fabtest.toml [faultsim] jobs."""
    return int(a.jobs or st.get("jobs") or s.cfg["faultsim"]["jobs"])


def _opts(items) -> dict:
    """--opt KEY[=VAL][,KEY[=VAL]...] (repeatable): {KEY: VAL}, VAL an int when it reads as
    one, else the string; a bare KEY is 1."""
    out = {}
    for s in (x for item in items or () for x in item.split(",")):
        k, eq, v = s.partition("=")
        k = k.strip()
        if not k:
            raise Fail(f"fabtest: --opt {s}: KEY or KEY=VAL", 2)
        if not eq:
            out[k] = 1
            continue
        try:
            out[k] = int(v)
        except ValueError:
            out[k] = v
    return out


def _yes(v) -> bool:
    return str(v or "").strip().lower() not in ("", "0", "no", "off", "false")


def _numbers(run: Path, name: str) -> dict:
    """The numbers of a check's JSON (clock.json, powerup.json), without its lists."""
    return {k: v for k, v in json.loads((run / name).read_text()).items() if not isinstance(v, list)}


def _run(a, st, w: Path, create: bool = False, writer: bool = False, new: bool = False) -> Path:
    """The run of a command (settings.run_name); new: a run this command makes, named only by
    -r / set_db run / $FABTEST_RUN (else a timestamp)."""
    global _RUN
    from fabtest import pipeline
    src = getattr(a, "configs_from", None)
    if src and not Path(src).is_file():
        raise Fail(f"fabtest: --from {src}: no such file", 2)
    if new:
        name = st.session.get("run") or os.environ.get("FABTEST_RUN")
        origin = "new" if not name else "named"
    else:
        name, origin = st.run_name(w, writer)
    run = pipeline.run_dir(w, name, create)
    _RUN = run
    if getattr(a, "configs_from", None):
        pipeline.use_configs(run, Path(a.configs_from))
    print(f"fabtest: run {run} ({origin})")
    return run


def _report_data(text: str) -> dict:
    """The numbers of a fabtest report text."""
    parts = {}
    for ln in text.splitlines():
        m = re.match(r"\s+(\S.*?)\s+(\d+) (?:faults: |sampled:)\s+([\d.]+)%(?: \+- ([\d.]+))?", ln)
        if m:
            parts[m[1]] = {"faults": int(m[2]), "coverage": float(m[3]), **({"pm95": float(m[4])} if m[4] else {})}
    m = re.search(r"(\d+) configs", text)
    return {"coverage": parts.get("all", {}).get("coverage"), "configs": int(m[1]) if m else None,
            "complete": "\n  INCOMPLETE" not in text, "outdated": "\n  OUTDATED" in text, "parts": parts}


def cmd_run(a, st):
    global _RUN
    from fabtest import pipeline
    proj = st.found["project"]
    if proj is None:
        raise Fail(f"fabtest run: no FABulous project at or above {st.start} (fabric.csv): cd into one, "
                   "or fabtest run PROJECT", 3)
    suite = st.suite() or "default"
    sample = a.sample if a.sample is not None else st.session.get("sample")
    _RUN = pipeline.run_all(proj, suite, st.session.get("run") or os.environ.get("FABTEST_RUN"), a.total,
                            None if sample is None else int(sample), a.jobs or (int(st.get("jobs")) if st.get("jobs") else None),
                            not a.no_export, Path(a.work) if a.work else st.found["work"], a.cfgtest, a.force, a.full_sim,
                            None if st.session.get("seed") is None else int(st.session["seed"]))
    text = (_RUN / "report.txt").read_text()
    return text, {"suite": suite, **_report_data(text)}


def cmd_init(a, st):
    from fabtest import project
    proj = st.found["project"]
    if proj is None:
        raise Fail(f"fabtest init: no FABulous project at or above {st.start} (fabric.csv): cd into one, "
                   "or fabtest init PROJECT", 3)
    w = project.init(proj, Path(a.work) if a.work else st.found["work"], a.force)
    return "", {"project": str(proj), "work": str(w)}


def cmd_info(a, st):
    from fabtest import spec
    w = st.work()
    s = spec.load(w)
    L = [s.summary()]
    for y, row in enumerate(s.grid):
        L.append(f"  Y{y:2d} " + " ".join(f"{(t or '.'):>14s}" for t in row))
    if a.bels:
        from fabtest import bels as belreg
        from fabtest.bels import std
        kinds = belreg.classify(s)
        count = Counter(t for _, t in s.tiles())
        for typ in sorted(count):
            k = kinds[typ]
            L.append(f"  {typ:16s} x{count[typ]:<3d} kind {k['kind']}" + (f" ({k['why']})" if k["why"] else ""))
            for (m, plug), n in sorted(Counter((m, pl) for _, m, pl in k["plugins"]).items()):
                L.append(f"      {m:40s} x{n}  {plug}")
        for m in s.d["top"]["macros"]:
            plug = None if m["module"] in s.d.get("opaque", ()) else std.macro_for(m["module"])
            L.append(f"  macro {m['module']} {m['inst']}: {plug.name if plug else 'opaque (X source)'}")
    return "\n".join(L) + "\n", {"rows": s.rows, "cols": s.cols, "grid": s.grid,
                                 "tiles": dict(Counter(t for _, t in s.tiles()))}


def cmd_synth(a, st):
    from fabtest import spec, synth
    w = st.work()
    s = spec.load(w)
    synth.build(s, w, _jobs(a, st, s), a.force, a.netlist, a.cells)


def cmd_route(a, st):
    from fabtest import config, pipeline, spec
    from fabtest.util import atomic_write_json
    opts = _opts(a.opt)
    w = st.work()
    run = _run(a, st, w, create=True, writer=True) if a.extend else _run(a, st, w, create=True, new=True)
    old = run / "configs.json"
    if old.exists() and not a.extend:
        if not a.force:
            raise Fail(f"fabtest route: run {run.name} holds configs: another -r, --extend to add to them, or --force "
                       "to move them aside", 3)
        dest = run / f"configs.{time.strftime('%Y%m%d-%H%M%S')}.json"
        old.rename(dest)
        print(f"fabtest route: the run's configs moved to {dest}")
    named = st.session.get("suite") or os.environ.get("FABTEST_SUITE")
    given = bool(a.sr_pulse or a.mem_init or opts or named)
    sr, mi = a.sr_pulse, a.mem_init
    suite = None
    if not a.extend or given:   # --extend alone: the options of the run's last pass
        suite = st.suite(run) if a.extend else st.suite()
    if suite:
        base = config.suite(suite)["route"]
        sr, mi, opts = sr or bool(base.get("sr_pulse")), mi or bool(base.get("mem_init")), {**base.get("opts", {}), **opts}
        print(f"fabtest route: the options of suite {suite} ({st.origin['suite']})")
        if not a.extend:
            atomic_write_json(run / "suite.json", {"suite": suite})
    pipeline.route(spec.load(w), run, a.configs, a.chains, a.extend, sr_pulse=sr, mem_init=mi, opts=opts,
                   inherit=a.extend and not given)
    if not a.extend and st.run_name(w)[0] != run.name:
        print(f"fabtest route: new run {run.name}; `fabtest use {run.name}` makes it the current run")


def _program(a, s):
    """--model, --clocking, --burst: the stimuli.Program, defaults from fabtest.toml [transition]."""
    from fabtest.sim import stimuli
    if a.model == "stuck" and not a.clocking and not a.burst:
        return stimuli.STEP
    if a.model == "stuck" and a.clocking == "free":
        raise Fail("fabtest: --clocking free is for --model transition", 2)
    if a.clocking == "free" and a.burst:
        raise Fail("fabtest: --burst goes with --clocking burst", 2)
    t = s.cfg["transition"]
    how = a.clocking or ("burst" if a.burst else t["clocking"])
    try:
        burst = tuple(int(x) for x in (a.burst or t["burst"]).split(","))
    except ValueError:
        raise Fail(f"fabtest: --burst {a.burst or t['burst']}: clocks per burst, e.g. 2,3", 2) from None
    return stimuli.Program(a.model, how, burst)


def cmd_sim(a, st):
    from fabtest import pipeline, spec
    w = st.work()
    s = spec.load(w)
    run = _run(a, st, w, create=bool(a.configs_from), writer=True)
    pipeline.use_configs(run, None)
    fs = s.cfg["faultsim"]

    def pick(v, k):
        v = st.session.get(k) if v is None else v
        return fs[k] if v is None else int(v)
    pipeline.faultsim(s, w, run, pick(a.sample, "sample"), pick(a.seed, "seed"), pick(a.chunk, "chunk"),
                      _jobs(a, st, s), a.force, drop=a.drop, states=a.states, prog=(prog := _program(a, s)))
    text = pipeline.report(s, run, prog)
    return text, _report_data(text)


def cmd_report(a, st):
    from fabtest import pipeline, spec
    w = st.work()
    if a.topic == "x":
        from fabtest.sim import xdiag
        text, out = xdiag.xreport(spec.load(w), w, _run(a, st, w), _only(a.only), a.gates)
        if a.output:
            Path(a.output).write_text(json.dumps(out, indent=1))
        return text, {"configs": out}
    if a.only or a.gates:
        raise Fail("fabtest report: --only and --gates are options of `report x`", 2)
    s = spec.load(w)
    text = pipeline.report(s, _run(a, st, w), _program(a, s))
    if a.output:
        Path(a.output).write_text(text)
    return text, _report_data(text)


def cmd_check(a, st):
    from fabtest import pipeline, spec
    w = st.work()
    s = spec.load(w)
    if a.late and a.topic != "clock":
        raise Fail("fabtest check: --late is an option of `check clock`", 2)
    if a.late:
        from fabtest.sim import lateclock
        text = lateclock.check(s, w, run := _run(a, st, w), a.states, _only(a.only), _jobs(a, st, s))
        return text, _numbers(run, "lateclock.json")
    if a.topic == "power":
        text = pipeline.powerup(s, w, run := _run(a, st, w), 400 if a.sample is None else a.sample,
                                2 if a.seed is None else a.seed, a.max_u, _jobs(a, st, s))
        return text, _numbers(run, "powerup.json")
    if a.topic == "clock":
        idx = _only(a.only) or list(range(8))
        if idx != list(range(idx[0], idx[0] + len(idx))):
            raise Fail(f"fabtest check clock: --only {a.only}: one range of configs, e.g. 0-7", 2)
        text = pipeline.clockcheck(s, w, run := _run(a, st, w), a.states, len(idx), start=idx[0], jobs=_jobs(a, st, s))
        return text, _numbers(run, "clock.json")
    from fabtest import export
    cfg = Path(a.configs_from) if a.configs_from else pipeline.run_dir(w, st.run_name(w)[0]) / "configs.json"
    ok = export.bitgen_check(s, w, cfg, _only(a.only) or [0, 1])
    return f"fabtest check bitgen: {'pass' if ok else 'FAIL'}\n", {"pass": ok}, 0 if ok else 1


def cmd_prove(a, st):
    from fabtest import pipeline, spec
    w = st.work()
    s = spec.load(w)
    return pipeline.untestable(s, w, _run(a, st, w, writer=True), _jobs(a, st, s))


def cmd_compact(a, st):
    from fabtest import pipeline, spec
    w = st.work()
    s = spec.load(w)
    if a.by == "reverse":   # fabtest tail's reverse-order compaction
        from fabtest.patterns.config import tail
        return "", {"new_run": str(tail.reverse_compact(s, w, _run(a, st, w), a.as_, _jobs(a, st, s)))}
    opts = _opts(a.opt)
    if set(opts) - {"fgrade"}:
        raise Fail(f"fabtest compact: --opt {', '.join(sorted(set(opts) - {'fgrade'}))}: only fgrade", 2)
    fg = bool(opts.get("fgrade"))
    if fg and a.by != "items":
        raise Fail("fabtest compact: --opt fgrade needs --by items", 2)
    text = pipeline.compact(s, w, _run(a, st, w), a.target, a.keep, a.as_, a.by, _jobs(a, st, s), fgrade=fg, force=a.force)
    return "", {"text": text}


def _carry_suite(src: Path, dst) -> None:
    """A run made from another keeps the suite it was routed with."""
    if isinstance(dst, Path) and dst.is_dir() and (src / "suite.json").exists() and not (dst / "suite.json").exists():
        (dst / "suite.json").write_text((src / "suite.json").read_text())


def cmd_pack(a, st):
    from fabtest import pipeline, spec
    opts = _opts(a.opt)
    w = st.work()
    s = spec.load(w)
    run = _run(a, st, w)
    out = pipeline.pack(s, w, run, a.configs, a.as_, a.time, a.types.split(",") if a.types else None,
                        _jobs(a, st, s), a.solver, tuple(k for k in a.kinds.split(",") if k), opts=opts,
                        weights=a.weights, order=a.order, force=a.force)
    _carry_suite(run, out)
    return "", {"new_run": str(out)}


def cmd_tail(a, st):
    from fabtest import spec
    from fabtest.patterns.config import tail
    if a.total is None:
        raise Fail("fabtest tail: --total N (configs in all) is needed", 2)
    w = st.work()
    s = spec.load(w)
    run = _run(a, st, w)
    out = tail.tail(s, w, run, a.total, a.round, a.mode, tuple(k for k in a.kinds.split(",") if k), a.pick,
                    _jobs(a, st, s), a.as_, a.solver, a.time, a.weights, a.order, _opts(a.opt), a.max_targets)
    _carry_suite(run, out)
    return "", {"new_run": str(out)}


def cmd_gaps(a, st):
    from fabtest import spec
    from fabtest.sim import gaps
    w = st.work()
    s = spec.load(w)
    return gaps.gaps(s, w, _run(a, st, w), _jobs(a, st, s), a.limit)


def cmd_timing(a, st):
    from fabtest import spec, timing
    if not a.corner or not a.layout:
        raise Fail("fabtest timing: --layout DIR (the hardened project) and one --corner NAME=RC:CELLS.lib[,MACRO.lib] "
                   "at least are needed", 2)
    if not 0 <= a.margin <= 100:
        raise Fail(f"fabtest timing: --margin {a.margin:g}: 0 to 100 percent", 2)
    w = st.work()
    s = spec.load(w)
    run = _run(a, st, w, writer=True)
    text = timing.timing(s, w, run, [timing.corner(c) for c in a.corner], Path(a.layout).expanduser(), _only(a.only),
                         _jobs(a, st, s), a.margin)
    return text, {"T_ns": json.loads((run / "timing" / "timing.json").read_text())["T_ns"]}


def cmd_export(a, st):
    from fabtest import export, pipeline, spec
    w = st.work()
    prog = _program(a, s := spec.load(w))
    if a.topic == "stil":
        from fabtest.export import stil
        return stil.stil(s, w, _run(a, st, w, writer=True), a.replay.split(",") if a.replay else None, prog, a.period)
    if a.period is not None:
        raise Fail("fabtest export: --period goes with `export stil`: the other files leave T open", 2)
    run = _run(a, st, w, create=bool(a.configs_from), writer=True)
    pipeline.use_configs(run, None)
    out = export.export(s, w, run, _only(a.only), a.canonical, a.port_test, a.led, prog)
    return "", {"export": str(out)}


def cmd_cfgtest(a, st):
    from fabtest import cfgtest, pipeline, spec
    w = st.work()
    s = spec.load(w)
    if a.build_only:
        cfgtest.build(s, w, a.force)
        return None
    if a.force:
        cfgtest.build(s, w, True)
    run = _run(a, st, w, create=bool(a.configs_from), writer=True)
    pipeline.use_configs(run, None)
    text = ""
    if not (a.untestable and cfgtest.up_to_date(w, run, _only(a.only), a.led)):
        text += cfgtest.run(s, w, run, _only(a.only), _jobs(a, st, s), a.led)
    if a.untestable:
        text += cfgtest.untestable(s, w, run)
    return text


def cmd_memtest(a, st):
    from fabtest import memtest, spec
    if a.inject < 0:
        raise Fail(f"fabtest memtest: --inject {a.inject}: a number of faults per type", 2)
    w = st.work()
    s = spec.load(w)
    name = st.session.get("run") or os.environ.get("FABTEST_RUN")
    return memtest.memtest(s, w, name, a.split, a.pnr_seed, a.inject, a.inject_seed, _jobs(a, st, s), a.force, a.ports)


def cmd_doctor(a, st):
    from fabtest import doctor
    rows = doctor.checks()
    text, ok = doctor.doctor(rows)
    data = {"ok": ok, "tools": [{"tool": n, "required": r, "version": v, "needed_by": need} for n, r, v, need in rows]}
    return text, data, 0 if ok else 4


def cmd_status(a, st):
    from fabtest import paths, status
    w = st.work()
    cur, origin = st.run_name(w)
    return status.status(w, cur, origin), {"project": str(st.found["project"] or ""), "results": str(paths.RESULTS / w.name),
                                           "current": cur, "runs": [r.name for r in st.runs(w)]}


def cmd_config(a, st):
    try:
        w = st.work()
    except Fail:
        w = None
    rows = st.table(w)
    n, v = max(len(r[0]) for r in rows), max(len(r[1]) for r in rows)
    return "".join(f"{k:{n}}  {val:{v}}  ({o})\n" for k, val, o in rows), {k: {"value": val, "from": o} for k, val, o in rows}


def cmd_use(a, st):
    w = st.work()
    if a.clear:
        st.use(w, None)
        return f"fabtest use: {w.name} has no current run now\n", {"current": None}
    if a.args:
        st.use(w, a.args[0])
    name, origin = st.run_name(w)
    return f"fabtest use: run {name or '-'} ({origin})\n", {"current": name, "from": origin}


TOPICS = {"report": ("x",), "export": ("stil",), "check": ("power", "clock", "bitgen")}
OLD = {   # command of fabtest 0.1: (command, topic) now
    "untestable": ("prove", None), "powerup": ("check", "power"), "clockcheck": ("check", "clock"),
    "bitgen-check": ("check", "bitgen"), "xreport": ("report", "x"), "stil": ("export", "stil")}
CMDS = {"run": cmd_run, "init": cmd_init, "info": cmd_info, "synth": cmd_synth, "route": cmd_route, "sim": cmd_sim,
        "faultsim": cmd_sim, "report": cmd_report, "check": cmd_check, "prove": cmd_prove, "compact": cmd_compact,
        "pack": cmd_pack, "tail": cmd_tail, "gaps": cmd_gaps, "timing": cmd_timing, "export": cmd_export, "cfgtest": cmd_cfgtest,
        "memtest": cmd_memtest, "doctor": cmd_doctor, "status": cmd_status, "config": cmd_config, "use": cmd_use}


def _common(p, top: bool = False, js: bool = True) -> None:
    """The options every command takes, before or after the command word."""
    d = None if top else argparse.SUPPRESS
    p.add_argument("-C", "--dir", default=d, metavar="DIR",
                   help="act as if started in DIR: a FABulous project, a work dir or a run")
    p.add_argument("-r", "--run", default=d, metavar="NAME", help="the run the command works in")
    p.add_argument("-j", "--jobs", type=int, default=d, metavar="N", help="threads / processes (default: fabtest.toml)")
    p.add_argument("-q", "--quiet", action="store_true", default=False if top else d, help="no progress on stderr")
    if js:
        p.add_argument("--json", action="store_true", default=False if top else d, help="the result as JSON on stdout")


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="fabtest", allow_abbrev=False,
                                 description="Configuration-only manufacturing test for FABulous eFPGA fabrics. "
                                             "Run it inside a FABulous project (or -C DIR).",
                                 epilog="fabtest COMMAND -h: the options of a command. fabtest config: the settings "
                                        "in effect and where each comes from.")
    ap.add_argument("-V", "--version", action=_Version)
    ap.add_argument("-f", "--file", metavar="FILE", help="run a Tcl script of fabtest commands (fabtest shell)")
    _common(ap, top=True)
    sub = ap.add_subparsers(dest="cmd", metavar="COMMAND")

    def add(name, help=None, aliases=(), js=True, **kw):
        p = sub.add_parser(name, allow_abbrev=False, aliases=list(aliases), **({"help": help} if help else {}), **kw)
        _common(p, js=js)
        p.add_argument("args", nargs="*", help=argparse.SUPPRESS)
        return p

    def force(p, text):
        p.add_argument("-f", "--force", action="store_true", help=text)

    def from_(p, text="a stored config set: copied into the run"):
        p.add_argument("--from", dest="configs_from", metavar="JSON", help=text)
        p.add_argument("--configs-from", dest="configs_from", action=_Old, new="--from")

    def opt(p, text):
        p.add_argument("--opt", action="append", metavar="KEY[=VAL],...", help=text)

    def program(p):
        p.add_argument("--model", choices=("stuck", "transition"), default="stuck",
                       help="faults: stuck-at (default), or transition: a net's rise or fall one clock late")
        p.add_argument("--clocking", choices=("burst", "free"),
                       help="burst: the inputs held for a few clocks at speed, outputs read after them; free: the "
                            "clock runs at speed, one vector per clock (default: fabtest.toml [transition])")
        p.add_argument("--burst", metavar="N,N", help="clocks per burst, in turn over the vectors (default 2,3)")

    p = add("run", "everything: init, synth, route, sim, report, export",
            usage="fabtest run [PROJECT] [options]")
    p.add_argument("--suite", default=argparse.SUPPRESS,
                   help="suite name (src/fabtest/suites) or file (default: [defaults] suite, else default)")
    p.add_argument("--total", type=int, metavar="N", help="configs in all (default: the suite's)")
    p.add_argument("--configs", dest="total", type=int, action=_Old, new="--total")
    p.add_argument("--sample", type=int, help="sampled faults, 0: every fault (default: fabtest.toml)")
    p.add_argument("--no-export", action="store_true")
    p.add_argument("--cfgtest", action="store_true", help="also the configuration-logic test")
    p.add_argument("--work", help="work dir (default: <root>/build/fabtest/<project>-<hash>)")
    force(p, "a run holding other configs or another fault sample: move them aside and redo")
    p.add_argument("--full-sim", action="store_true",
                   help="simulate every fault under every config (default: a fault is dropped once "
                        "detected; same coverage). For compact, and the best config order in export's plan")
    p = add("init", "copy and parse a FABulous project", usage="fabtest init [PROJECT] [options]")
    p.add_argument("--work")
    force(p, "also when up to date")
    p = add("info", "show what fabtest knows about a fabric")
    p.add_argument("--bels", action="store_true")
    p = add("synth", "gate-level netlist and fault list")
    p.add_argument("--netlist", metavar="DIR", help="take the tiles from this hardened project (Tile/<T>/macro/"
                   "final_views/nl/<T>.nl.v, or DIR/<T>.nl.v), kept for later steps; 'rtl': back to the RTL")
    p.add_argument("--cells", type=Path, metavar="LIB", help="with --netlist: the PDK's liberty file (.lib)")
    force(p, "also when up to date")
    p = add("route", "routed test configs (LUT chain backbone)")
    p.add_argument("--configs", type=int, default=24, metavar="N", help="configs to route (default 24)")
    p.add_argument("--chains", type=int, help="chains per row (default 2; --extend: the last pass's)")
    p.add_argument("--extend", action="store_true",
                   help="add configs to the run's configs.json (without --sr-pulse / --mem-init / --opt / "
                        "--suite: the options of its last pass)")
    p.add_argument("--suite", default=argparse.SUPPRESS,
                   help="the route options of a suite ([opts], sr_pulse, mem_init), --opt on top of them "
                        "(default: [defaults] suite; --extend: the suite the run was routed with)")
    p.add_argument("--sr-pulse", action="store_true",
                   help="LUT flops' SR from a pad, 1 in the first vector only (rotated pad, reset tree)")
    p.add_argument("--mem-init", action="store_true",
                   help="with the SR pulse: BlockRAM words written in the first 8 vectors, the pulse after them")
    opt(p, "experiment options (repeatable; fab_router.OPTS), e.g. idx0=1152,cutfix")
    force(p, "the run holds configs: move them aside and route new ones")
    p = add("sim", "sampled fault simulation, resumable in chunks", aliases=("faultsim",))
    p.add_argument("--sample", type=int, help="0: every fault (default: fabtest.toml, 2000)")
    p.add_argument("-s", "--seed", type=int, help="seed of the fault sample (default: fabtest.toml)")
    p.add_argument("--chunk", type=int)
    from_(p)
    force(p, "the run holds another sample: move it to faultsim/stale/ and simulate this one")
    p.add_argument("--drop", action="store_true",
                   help="fault dropping: configs in order, each only on the faults no earlier config "
                        "detects (- in the chunks; faultsim/curve.json)")
    p.add_argument("--states", type=int, metavar="N",
                   help="also count a fault detected from every one of N random power-up states "
                        "(default: 8 on hardened tiles, else 0)")
    program(p)
    p = add("report", "coverage from the fault simulation results; report x: X per pad output and vector",
            usage="fabtest report [x] [options]")
    p.add_argument("-o", "--output", metavar="FILE", help="also write the report (x: the per-config entries, JSON)")
    p.add_argument("--only", help="x: config indices, e.g. 0,1 or 0-3")
    p.add_argument("--gates", action="store_true", help="x: also the gate-level fault-free run (model pessimism)")
    program(p)
    p = add("check", "power: power-up check of the X-only faults; clock: clock-network faults under random "
                     "power-up states; bitgen: canonical .bin = FABulous bit_gen of the FASM",
            usage="fabtest check {power,clock,bitgen} [options]")
    p.add_argument("--sample", type=int, help="power: sampled X-only faults (default 400)")
    p.add_argument("-s", "--seed", type=int, help="power: seed of that sample (default 2)")
    p.add_argument("--max-u", type=int, default=10, help="power: largest undecided set enumerated")
    p.add_argument("--states", type=int, default=4, help="clock: random power-up states per fault")
    p.add_argument("--late", action="store_true", help="clock: slow clock buffers instead of stuck clocks (every config)")
    p.add_argument("--only", help="clock: a range of configs (default 0-7); bitgen: config indices (default 0,1)")
    from_(p, "bitgen: a config JSON (default: the run's configs)")
    p = add("prove", "SAT proof of the undetected faults that no test can detect")
    p = add("compact", "fewer configs: greedy set cover of the fault simulation")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--target", type=float, help="percent of what all configs detect (default 100)")
    g.add_argument("--keep", type=int, metavar="N", help="keep the N best configs instead")
    g.add_argument("--configs", dest="keep", type=int, action=_Old, new="--keep")
    p.add_argument("--as", dest="as_", metavar="NAME", help="name of the new run (default: <run>_c<N>)")
    p.add_argument("--to", dest="as_", action=_Old, new="--as")
    p.add_argument("--by", choices=("faults", "items", "reverse"), default="faults",
                   help="cover the run's fault simulation, or the router items of every config; reverse: "
                        "simulate the configs last to first with dropping, keep those with a first detection")
    opt(p, "fgrade=1 (with --by items): the items of the route --opt fgrade grade")
    force(p, "replace an earlier compaction of the run")
    p = add("pack", "more configs for the undetected faults: fault-targeted bin packing")
    p.add_argument("--configs", type=int, default=8, metavar="N", help="configs to add (default 8)")
    p.add_argument("--as", dest="as_", metavar="NAME", help="name of the new run (default: <run>_p<N>)")
    p.add_argument("--to", dest="as_", action=_Old, new="--as")
    p.add_argument("--types", help="only faults of these tile types, e.g. LUT4AB,DSP,DSP_top,DSP_bot")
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
    opt(p, "experiment options, as fabtest route --opt, over those of the run's last pass")
    force(p, "replace an earlier packing of the run")
    p = add("tail", "more configs in rounds, each simulated with dropping before the next")
    p.add_argument("--total", type=int, metavar="N", help="configs in all (needed)")
    p.add_argument("--to", dest="total", type=int, action=_Old, new="--total")
    p.add_argument("--round", type=int, default=8, help="configs per round")
    p.add_argument("--mode", choices=("router", "pack", "auto"), default="router")
    p.add_argument("--kinds", default="mux,carry,ensr", help="pack target kinds")
    p.add_argument("--pick", type=int, default=1, help="candidate rounds per round (bias offsets 1152 apart); "
                                                       "the one detecting most sampled faults is kept")
    p.add_argument("--as", dest="as_", metavar="NAME", help="the new run (default: <run>_<mode><total>)")
    p.add_argument("--name", dest="as_", action=_Old, new="--as")
    p.add_argument("--solver", choices=("cpsat", "greedy", "hint"), default="greedy")
    p.add_argument("--time", type=float, default=120, help="CP-SAT time limit per round, seconds")
    p.add_argument("--order", choices=("weight", "rarity"), default="weight")
    p.add_argument("--weights", help="a fabtest gaps JSON for pack's fault weights")
    p.add_argument("--max-targets", type=int, default=1000, help="pack target codes per round")
    opt(p, "as fabtest route --opt (e.g. reopen=2)")
    p = add("gaps", "why the undetected faults are missed: fault dictionary and classes")
    p.add_argument("--limit", type=int, help="only the first N undetected faults (a smoke)")
    p = add("timing", "the shortest time between the pulses of a burst, per config: OpenSTA on the hardened tiles")
    p.add_argument("--layout", metavar="DIR", help="the hardened project of synth --netlist, with the tiles' wire delays "
                                                   "(Tile/<T>/macro/final_views/spef)")
    p.add_argument("--corner", action="append", metavar="NAME=RC:LIB[,LIB...]",
                   help="a corner, once each: the wire corner (min, nom, max), the cells' liberty file, those of the macros")
    p.add_argument("--only", metavar="0,3-5", help="these configs only")
    p.add_argument("--margin", type=float, default=10.0, metavar="PCT", help="added to the slowest corner's time (default 10)")
    p = add("export", "bitstreams, vectors, Icarus testbench, plan, manifest; export stil: the export as an "
                      "IEEE 1450 STIL test program", usage="fabtest export [stil] [options]")
    from_(p)
    p.add_argument("--only", help="config indices, e.g. 0,1 or 0-3")
    p.add_argument("--canonical", action="store_true", help="frames 0..F-1 (bit_gen order)")
    p.add_argument("--port-test", action="store_true", help="also the configuration-port test (bitbang, UART)")
    p.add_argument("--led", action="store_true", help="with --port-test: also the checksum and status LED test")
    p.add_argument("--replay", help="stil: patterns to replay from the STIL file on the fabric RTL, e.g. FF00,FF01")
    p.add_argument("--period", type=float, metavar="NS",
                   help="stil, with bursts: T, the time between the pulses of a burst (default 100, a placeholder)")
    program(p)
    p = add("cfgtest", "configuration logic (ConfigFSM, frame registers, UART, bitbang)")
    from_(p)
    p.add_argument("--only", help="the configs loaded (default: the first two kept)")
    p.add_argument("--build-only", action="store_true", help="the netlist and fault list only")
    force(p, "rebuild the netlist")
    p.add_argument("--led", action="store_true",
                   help="also the checksum and status LED (about 4.2 million clocks more)")
    p.add_argument("--untestable", action="store_true",
                   help="SAT proof of the missed faults (after the run; a run up to date is kept)")
    p = add("memtest", "BlockRAM test: a soft memory BIST in the fabric (autoMBIST, nextpnr); "
                       "-r: its run (default memtest, or memtest_split)")
    p.add_argument("--split", action="store_true", help="one config per data pattern instead of one for all five")
    p.add_argument("--pnr-seed", type=int, default=1, help="nextpnr's placement seed")
    p.add_argument("--seed", dest="pnr_seed", type=int, action=_Old, new="--pnr-seed")
    p.add_argument("--inject", type=int, default=0, metavar="N",
                   help="then N random storage faults per type, simulated on the BlockRAM RTL")
    p.add_argument("--inject-seed", type=int, default=1)
    p.add_argument("--ports", action="store_true",
                   help="then every stuck-at fault of the BlockRAMs' port logic, simulated on gates (needs fabtest synth)")
    force(p, "build again (the earlier build moves to stale/)")
    add("doctor", "are the tools there that the steps need")
    add("status", "what a work dir holds and the latest results of its runs")
    add("config", "the settings in effect and where each comes from")
    p = add("use", "make NAME the fabric's current run (no NAME: show it)", usage="fabtest use [NAME | --clear]")
    p.add_argument("--clear", action="store_true", help="no current run")
    p = add("shell", "Tcl session shell: the commands above, set_db / get_db for the session's settings")
    p.add_argument("-f", "--file", metavar="FILE", default=argparse.SUPPRESS, help="run this script first")
    p.add_argument("-i", "--interactive", action="store_true", help="with -f: stay at the prompt after the script")
    # the commands of fabtest 0.1: not listed, they say what replaces them
    add("untestable")
    p = add("powerup")
    p.add_argument("--sample", type=int)
    p.add_argument("--seed", type=int)
    p.add_argument("--max-u", type=int, default=10)
    p = add("clockcheck")
    p.add_argument("--states", type=int, default=4)
    p.add_argument("--configs", type=int, default=8)
    p.add_argument("--from", dest="start", type=int, default=0)
    p = add("bitgen-check")
    p.add_argument("--configs-from")
    p.add_argument("--only")
    p = add("xreport", js=False)
    p.add_argument("--only")
    p.add_argument("--gates", action="store_true")
    p.add_argument("--json", dest="output")
    p = add("stil")
    p.add_argument("--replay")
    return ap


def _legacy(a) -> None:
    """A command of fabtest 0.1 as the one that replaced it."""
    new, topic = OLD[a.cmd]
    warn(f"'{a.cmd}' is now '{new}{' ' + topic if topic else ''}' (the old name goes with fabtest 0.3)")
    if a.cmd == "clockcheck":
        a.only = f"{a.start}-{a.start + a.configs - 1}"
    if a.cmd == "xreport":
        a.json = False
    for k, v in (("only", None), ("configs_from", None), ("sample", None), ("seed", None), ("max_u", 10),
                 ("states", 4), ("late", False), ("gates", False), ("output", None), ("replay", None)):
        if not hasattr(a, k):
            setattr(a, k, v)
    a.cmd, a.topic = new, topic


@contextlib.contextmanager
def _progress(quiet: bool):
    """Everything a step prints (and the tools it starts) goes to stderr, or nowhere: stdout
    is the result's."""
    sys.stdout.flush()
    keep = os.dup(1)
    null = os.open(os.devnull, os.O_WRONLY) if quiet else None
    os.dup2(2 if null is None else null, 1)
    try:
        yield
    finally:
        sys.stdout.flush()
        os.dup2(keep, 1)
        os.close(keep)
        if null is not None:
            os.close(null)


def execute(argv: list[str], session: dict | None = None) -> tuple[dict, int]:
    """One command: (its result as a dict, exit status). The result text (or, with --json,
    the dict) goes to stdout. session: settings of a session shell, under the flags."""
    global _RUN

    ap = parser()
    a = ap.parse_args(argv)
    if a.cmd is None:
        if not a.file:
            ap.error("a command is needed (fabtest -h)")
        a.cmd, a.interactive, a.args = "shell", False, []
    topic = None
    if a.cmd in OLD:
        _legacy(a)
        topic = a.topic
    args = list(a.args)
    if a.cmd in TOPICS and topic is None and args and args[0] in TOPICS[a.cmd]:
        topic = args.pop(0)
    start = a.dir
    if a.cmd != "use" and args and (a.cmd in ("run", "init") or Path(args[0]).is_dir()):
        if a.cmd not in ("run", "init"):
            warn(f"the directory argument ({args[0]}) is not needed any more: cd into the project, a work dir "
                 "or a run, or pass -C DIR (the argument goes with fabtest 0.3)")
        start = args.pop(0)
    if a.cmd == "check" and topic is None:
        ap.error("check: one of power, clock, bitgen")
    if args and a.cmd != "use" or len(args) > 1:
        ap.error(f"{a.cmd}: unexpected argument {args[0]}")
    a.topic, a.args = topic, args
    ses = dict(session or {})
    for k in ("run", "suite"):
        if getattr(a, k, None):
            ses[k] = getattr(a, k)
    quiet = a.quiet or _yes(ses.get("quiet"))
    if a.cmd == "shell":   # its commands come back through execute
        ses.update({k: v for k, v in (("project", start), ("jobs", a.jobs), ("quiet", quiet or None)) if v})
        from fabtest import shell
        return {"command": "shell"}, shell.run(a.file, ses, interactive=a.file is None or a.interactive)
    _RUN, t0, err, out = None, time.time(), None, None
    try:
        with _progress(quiet):
            st = Settings(ses, start)
            out = CMDS[a.cmd](a, st)
    except SystemExit as e:
        err = None if e.code in (None, 0) else str(e.code)[:300]
        raise
    except BaseException as e:
        err = f"{type(e).__name__}: {e}"[:300]
        raise
    finally:
        if _RUN is not None:
            _record(_RUN, list(argv), t0, err)
    out = out if isinstance(out, tuple) else (out, None)
    text, data, status = out if len(out) == 3 else (*out, 0)
    data = {"command": a.cmd + (f" {topic}" if topic else ""), **({"run": str(_RUN)} if _RUN is not None else {}),
            **({"text": text} if data is None and text else data or {})}
    if a.json:
        print(json.dumps(data, indent=1))
    elif text:
        print(text, end="")
    sys.stdout.flush()
    return data, status


def main(argv=None) -> None:
    try:
        _, status = execute(list(sys.argv[1:] if argv is None else argv))
    except Fail as e:
        print(e.code, file=sys.stderr)
        sys.exit(e.status)
    sys.exit(status)
