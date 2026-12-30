#!/usr/bin/env python3
"""Safety rules of work and run directories, without simulating (about 20 s on the demo):
nothing is deleted without --force, writes are atomic, compiled code is built once under
a lock, netlist keys survive an identical re-synth, and wrong arguments get a clear error.

  python3 tests/cli/test_safety.py
"""
from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import DEMO_PROJECT, ROOT, TEST_RUNS, demo_work  # noqa: E402

BASE = TEST_RUNS / "safety"


def refused(fn, *a, **k) -> str | None:
    """The SystemExit message of fn(*a, **k), or None when it returned."""
    try:
        fn(*a, **k)
    except SystemExit as e:
        return str(e)
    return None


def t_atomic(fails: list) -> None:
    from fabtest import util
    d = BASE / "atomic"
    d.mkdir(parents=True, exist_ok=True)
    f = d / "x.json"
    util.atomic_write_text(f, "old")
    try:
        with util.atomic_open(f) as fh:
            fh.write("half")
            raise RuntimeError("crash")
    except RuntimeError:
        pass
    if f.read_text() != "old":
        fails.append("atomic_open: a failed write keeps the old file")
    util.atomic_write_json(f, {"a": 1})
    if json.loads(f.read_text()) != {"a": 1} or [p.name for p in d.iterdir()] != ["x.json"]:
        fails.append("atomic writes: new content, no temporary files left")


def t_built(fails: list) -> None:
    from fabtest import util
    d = BASE / "built"
    shutil.rmtree(d, ignore_errors=True)
    calls = []

    def build(tmp: Path) -> None:
        calls.append(1)
        time.sleep(0.2)
        tmp.write_text("lib")
    out = []
    th = [threading.Thread(target=lambda: out.append(util.built(d, "lib", ".so", ["src", "flags"], build)))
          for _ in range(8)]
    for t in th:
        t.start()
    for t in th:
        t.join()
    if len(calls) != 1 or len(set(out)) != 1 or out[0].read_text() != "lib":
        fails.append(f"built: 8 threads build once ({len(calls)} builds)")
    if util.built(d, "lib", ".so", ["src", "other flags"], build) == out[0]:
        fails.append("built: another key, another file")


def t_suite(fails: list) -> None:
    from fabtest import config
    d = BASE / "cwd"
    (d / "demo").mkdir(parents=True, exist_ok=True)   # a FABulous project called demo
    old = os.getcwd()
    os.chdir(d)
    try:
        s = config.suite("demo")
        if s["name"] != "demo" or not s["passes"]:
            fails.append("suite demo: from a directory that holds demo/")
        msg = refused(config.suite, "nosuch") or ""
        if "known: " not in msg:
            fails.append("suite nosuch: lists the known suites")
    finally:
        os.chdir(old)
    # plain suites keep their recipe (no option keys); recommended: options on every route pass, a tail step
    if config.suite("demo")["passes"] != [{"configs": 96, "chains": 2}]:
        fails.append("suite demo: a plain pass is configs and chains only")
    ps = config.suite("recommended")["passes"]
    tail = {"mode": "pack", "round": 8, "kinds": ["mux", "carry"], "solver": "greedy", "sample": 10000, "seed": 3}
    if [p["configs"] for p in ps] != [24, 24, 40, 8] or ps[1] != {"configs": 24, "tail": tail} or \
            any(ps[i].get("sr_pulse") != 1 or ps[i].get("mem_init") != 1 or ps[i]["opts"].get("chainvar") != 31 or
                [ps[i]["opts"].get(k, 0) for k in ("wioreg", "launch", "memq", "brtog", "brsel", "brroll", "brtogp", "brc")] !=
                [3, 1, 1, 2, 1, 1, 1, 2]
                for i in (0, 2, 3)) or \
            any(ps[3]["opts"].get(k) != v for k, v in {"en": 1, "enoff": 0, "enrot": 1, "keep": 1}.items()):
        fails.append(f"suite recommended: route, tail, route with the options ({ps})")
    bad = {"tail first": '[[pass]]\nconfigs = 2\ntail = "pack"\n',
           "tail key": '[[pass]]\nconfigs = 2\n[[pass]]\nconfigs = 2\ntail = "pack"\nrounds = 2\n',
           "tail mode": '[[pass]]\nconfigs = 2\n[[pass]]\nconfigs = 2\ntail = "fast"\n',
           "opts text": '[opts]\njitter = "5"\n[[pass]]\nconfigs = 2\n',
           "top key": 'sr-pulse = true\n[[pass]]\nconfigs = 2\n',
           "pass key": 'mem_init = true\n[[pass]]\nconfigs = 2\nsample = 3\n'}
    for what, text in bad.items():
        f = d / "bad.toml"
        f.write_text(text)
        if not refused(config.suite, str(f)):
            fails.append(f"suite file with a bad {what}: refused")
    from fabtest import pipeline
    if not refused(pipeline.tail_seed_check, ps, 3, 2000) or not refused(pipeline.tail_seed_check, ps, 1, 0) or \
            refused(pipeline.tail_seed_check, ps, 1, 2000):
        fails.append("tail_seed_check: the report's sample must not be the tail step's (nor every fault)")


def t_cli(fails: list) -> None:
    from fabtest import cli
    if cli._only("0-2,5") != [0, 1, 2, 5] or cli._only(None) is not None:
        fails.append("--only: ranges")
    if not refused(cli._only, "a,b"):
        fails.append("--only: a clear error for a bad list")
    r = subprocess.run([str(ROOT / "scripts" / "fabtest"), "--version"], capture_output=True, text=True)
    if r.returncode != 0 or not r.stdout.startswith("fabtest "):
        fails.append("--version")
    if cli._work(str(DEMO_PROJECT)) != demo_work():
        fails.append("a FABulous project where a work dir is taken: its work dir")
    msg = refused(cli._work, str(BASE / "nowhere")) or ""
    if "fabtest init" not in msg:
        fails.append("neither work dir nor project: says what to run")


def _run_files(run: Path, n_cfg: int = 2) -> None:
    (run / "faultsim").mkdir(parents=True, exist_ok=True)
    (run / "configs.json").write_text(json.dumps({"configs": [{} for _ in range(n_cfg)], "log": []}))
    names = [f"FF{c:02d}" for c in range(n_cfg)]
    with (run / "faultsim" / "chunk_0000.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "path", "polarity", *names])
        w.writerow([0, "a", 0, "D", "U"])
        w.writerow([1, "b", 1, "U", "D"])
        w.writerow([2, "c", 0, "D", "D"])
    (run / "faultsim" / "sample.json").write_text(json.dumps({"seed": 1, "n": 3, "of": 3, "chunk": 2000}))
    (run / "faultsim" / "configs.json").write_text(json.dumps({"kept": names, "left_out": []}))


def t_runs(fails: list, w: Path) -> None:
    from fabtest import paths, pipeline, spec as specmod
    paths.RESULTS = BASE / "results"
    shutil.rmtree(paths.RESULTS, ignore_errors=True)
    base = paths.RESULTS / w.name
    if not refused(pipeline.run_dir, w, "nosuch") or (base / "nosuch").exists():
        fails.append("run_dir: a missing run is an error and is not created")
    # fabtest run on configs it did not route: refused, left in place
    s = specmod.load(w)
    run = base / "routed_alone"
    _run_files(run)
    before = (run / "configs.json").read_bytes()
    if not refused(pipeline.route_suite, s, run, [{"configs": 2, "chains": 2}]) or \
            (run / "configs.json").read_bytes() != before:
        fails.append("route_suite: configs not made by `fabtest run` are refused and kept")
    # compact: never over another run or over itself
    src, other = base / "src", base / "other"
    _run_files(src)
    _run_files(other)
    if not refused(pipeline.compact, None, w, src, name="other") or not (other / "faultsim" / "chunk_0000.csv").exists():
        fails.append("compact --to an existing run: refused, the run kept")
    if not refused(pipeline.compact, None, w, src, name="src") or not (src / "faultsim" / "chunk_0000.csv").exists():
        fails.append("compact --to the run itself: refused")
    pipeline.compact(None, w, src)
    if not refused(pipeline.compact, None, w, src):   # again: its own earlier compaction is kept ...
        fails.append("compact: an earlier compaction of the run is replaced without --force")
    pipeline.compact(None, w, src, force=True)        # ... unless --force
    if not (base / "src_c2" / "configs.json").exists():
        fails.append("compact: the default run name, twice")
    # results of other configs than the run's now: compact refuses them, the report says so
    sj = src / "faultsim" / "sample.json"
    meta = json.loads(sj.read_text())
    sj.write_text(json.dumps({**meta, "configs": "other"}))
    if "other configs" not in (refused(pipeline.compact, None, w, src, name="late") or ""):
        fails.append("compact: a fault simulation of other configs is refused")
    if "OUTDATED (other configs)" not in pipeline.report(s, src):
        fails.append("report: a fault simulation of other configs is called outdated")
    sj.write_text(json.dumps({**meta, "n": 5, "of": 9}))
    if "INCOMPLETE: 3 of the 5" not in pipeline.report(s, src):
        fails.append("report: an unfinished sample is called incomplete")
    # one simulation of a run at a time (flock counts per open file: also within a process)
    from fabtest import util
    with util.only_one(src / "faultsim" / ".lock", "busy"):
        if "another process" not in (refused(pipeline.faultsim, s, w, src) or ""):
            fails.append("faultsim: a second one on the same run is refused")
    # moved aside in an order that a crash cannot turn into a wrong result: sample.json last
    order, rename = [], Path.rename
    Path.rename = lambda p, q: (order.append(p.name), rename(p, q))[1]
    try:
        pipeline._retire(src / "faultsim", "a test")
    finally:
        Path.rename = rename
    if len(order) < 3 or order[-1] != "sample.json":
        fails.append(f"stale results are moved with sample.json last ({order})")


def t_export(fails: list, w: Path) -> None:
    """What an export takes from the run and leaves of an older one, without building one."""
    from fabtest import export, pipeline, spec as specmod
    from fabtest.cfgtest import kept_configs
    s = specmod.load(w)
    run = BASE / "results" / w.name / "exp"
    _run_files(run)
    ex = run / "export"
    ex.mkdir()
    (ex / "manifest.json").write_text("{}")
    if "configs 0 to 1" not in (refused(export.export, s, w, run, [7]) or "") or not (ex / "manifest.json").exists():
        fails.append("export --only of a config that is not there: refused, the export kept")
    plan = export.cover_plan(run, {"FF01": 1.0})
    if [p["config"] for p in plan] != ["FF01"] or round(plan[-1]["coverage"]) != 67:
        fails.append(f"export plan: only over the exported configs ({plan})")
    if kept_configs(s, w, run) != [0, 1]:
        fails.append("cfgtest: the configs of the run's fault simulation")
    sj = run / "faultsim" / "sample.json"
    sj.write_text(json.dumps({**json.loads(sj.read_text()), "configs": "other"}))
    if pipeline.outdated(s, w, run, run / "faultsim") != "other configs" or not refused(kept_configs, s, w, run):
        fails.append("cfgtest: a fault simulation of other configs is refused")


def t_tools(fails: list) -> None:
    from fabtest import doctor
    f = BASE / "broken"
    f.write_text("#!/bin/sh\necho error while loading shared libraries\nexit 127\n")
    f.chmod(0o755)
    if doctor._run([str(f)]) is not None or not doctor._run(["sh", "-c", "echo 1.0"]):
        fails.append("doctor: a tool that fails is missing")


def t_init(fails: list) -> None:
    """An init that stops halfway is not up to date."""
    from fabtest import project
    w = BASE / "initwork"
    project.init(DEMO_PROJECT, w)
    keep = shutil.copytree

    def crash(*a, **k):
        raise KeyboardInterrupt
    shutil.copytree = crash
    try:
        project.init(DEMO_PROJECT, w, force=True)
    except KeyboardInterrupt:
        pass
    finally:
        shutil.copytree = keep
    project.init(DEMO_PROJECT, w)
    if not list((w / "project").rglob("*.v")):
        fails.append("init: up to date after one that was interrupted")


def t_globals(fails: list) -> None:
    """The router options of pack and tail end with them."""
    from fabtest import pipeline
    from fabtest.patterns.config import fab_router as fr, tail
    before = (fr.SR_PULSE, fr.MEM_INIT, fr.CHAINS, fr.OPTS)

    @pipeline.pass_globals()
    def step():
        fr.SR_PULSE, fr.MEM_INIT, fr.CHAINS, fr.OPTS = 1, 1, 5, {"en": 1}
        raise SystemExit("x")
    refused(step)
    if (fr.SR_PULSE, fr.MEM_INIT, fr.CHAINS, fr.OPTS) != before:
        fails.append("router options: put back after a failed step")
    if not hasattr(pipeline.pack, "__wrapped__") or not hasattr(tail.tail, "__wrapped__"):
        fails.append("router options: pack and tail put them back")


def t_stale(fails: list) -> None:
    from fabtest import pipeline, synth
    work = BASE / "work"
    out = work / "synth"
    shutil.rmtree(work, ignore_errors=True)
    out.mkdir(parents=True)
    nl = {"modules": {"top": {"ports": {}, "cells": {}, "netnames": {}}}}
    synth.write_netlist(out, nl)
    k1, legacy1 = synth.netlist_key(work), synth.legacy_key(out / "netlist.json")
    st = (out / "netlist.json").stat()
    os.utime(out / "netlist.json", (st.st_atime, st.st_mtime - 10))   # an older file, same content
    legacy0 = synth.legacy_key(out / "netlist.json")
    synth.write_netlist(out, nl)   # the same netlist again (a re-synth)
    if not (synth.netlist_ok(work, k1) and synth.netlist_ok(work, legacy1) and synth.netlist_ok(work, legacy0)):
        fails.append("netlist key: an identical re-synth keeps the old keys valid")
    synth.write_netlist(out, {"modules": {"top": {"ports": {}, "cells": {}, "netnames": {"n": {"bits": [2]}}}}})
    if synth.netlist_ok(work, k1) or synth.netlist_ok(work, legacy1):
        fails.append("netlist key: another netlist invalidates the old keys")
    meta = {"seed": 1, "n": 3, "of": 3, "chunk": 2000, "configs": "c", "netlist": synth.netlist_key(work),
            "vectors": 54, "kernel": "k", "osc": "local", "limit_factor": 200}
    cases = [({**meta}, None), ({**meta, "seed": 2}, "sample"), ({**meta, "n": 2}, "sample"),
             ({**meta, "configs": "d"}, "inputs"), ({**meta, "kernel": "j"}, "inputs"),
             ({k: v for k, v in meta.items() if k not in ("kernel", "osc", "limit_factor")}, None),   # older fabtest
             ({**meta, "netlist": k1}, "inputs")]
    for old, want in cases:
        got = pipeline._stale(old, meta, work)
        if (got and got[0]) != want:
            fails.append(f"stale chunks: {old} -> {got}, want {want}")
    # the stimulus / model code (sample.json "stim"): another one is stale, none stored is not
    new = {**meta, "stim": "s2"}
    for old, want in (({**meta, "stim": "s1"}, "inputs"), ({**meta, "stim": "s2"}, None), (meta, None)):
        got = pipeline._stale(old, new, work)
        if (got and got[0]) != want:
            fails.append(f"stale chunks (stim): {old.get('stim')} -> {got}, want {want}")
    # drop mode (faultsim --drop, sample.json "drop"): the other mode is another sample
    dm = {**meta, "drop": True}
    for old, new, want in ((dm, meta, "sample"), (meta, dm, "sample"), (dm, dm, None), (meta, meta, None)):
        got = pipeline._stale(old, new, work)
        if (got and got[0]) != want:
            fails.append(f"stale chunks (drop): {old.get('drop')} / {new.get('drop')} -> {got}, want {want}")


def t_config_text(fails: list) -> None:
    from fabtest import pipeline
    cfgs = [{}, {"X1Y1": {}}, {"X1Y1": {"o": 3, "__ci": ["A", "H"], "__rst_at": [0, 5]}, "X0Y2": {"é\n\"": 1.5}},
            {"X2Y2": {"__lut": {"A": {"tt": 65535}, "B": True}, "__ini": {"p": []}}}]
    texts: dict = {}
    for n in (0, 1, 2, 4, 4):   # a growing set with one cache, as route's checkpoints
        rest = {"log": [{"gain": n}][:n], "chains": 2, "passes": [{"configs": n, "opts": {}}],
                "items": {"total": 3, "shown": n}}
        if pipeline._config_set_text(cfgs[:n], rest, texts) != json.dumps({"configs": cfgs[:n], **rest}, indent=0):
            fails.append(f"configs.json text: {n} configs differ from json.dumps")


def main() -> None:
    fails: list = []
    shutil.rmtree(BASE, ignore_errors=True)
    BASE.mkdir(parents=True)
    w = demo_work()
    for t in (t_atomic, t_built, t_suite, t_cli, t_stale, t_config_text, t_init, t_globals, t_tools):
        t(fails)
    t_runs(fails, w)
    t_export(fails, w)
    for f in fails:
        print("  FAIL " + f)
    print(f"test_safety: {'pass' if not fails else 'FAIL'} ({len(fails)} failures)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
