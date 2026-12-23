#!/usr/bin/env python3
"""The command line's front end: where fabtest finds its project, data root and run, the
old spellings, the output rules and the session shell.

  python3 tests/cli/test_front.py [--work build/fabtest/F1-<hash>]

Part 1 needs no fabric: a made-up work dir with made-up runs in build/tests/front/.
Part 2, on an F1 work dir when one is there: route --suite gives the configs of the same
options as --opt flags, and a session-shell script those of the one-shot commands.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import ROOT, TEST_RUNS  # noqa: E402

BASE = TEST_RUNS / "front"
FAB = str(ROOT / "scripts" / "fabtest")
SUITE = 'name = "t"\nsr_pulse = true\nmem_init = true\n[opts]\nchainvar = 31\njitter = 5\n[[pass]]\nconfigs = 2\n'


def fabtest(*args, cwd=None, env=None, stdin=None) -> subprocess.CompletedProcess:
    e = {k: v for k, v in os.environ.items() if k not in ("FABTEST_ROOT", "FABTEST_RUN", "FABTEST_DIR",
                                                           "FABTEST_SUITE", "FABTEST_RESULTS")}
    e.update(FABTEST_CONFIG=str(BASE / "user.toml"), **(env or {}))
    return subprocess.run([FAB, *map(str, args)], capture_output=True, text=True, cwd=cwd or BASE, env=e, input=stdin)


def made_up() -> tuple[Path, Path]:
    """root/build/fabtest/fab-0 (a work dir by its spec.json) with the runs a, b, c."""
    root = BASE / "root"
    work = root / "build" / "fabtest" / "fab-0"
    work.mkdir(parents=True)
    (work / "spec.json").write_text("{}")
    for i, name in enumerate("abc"):
        run = root / "results" / "fab-0" / name
        run.mkdir(parents=True)
        (run / "configs.json").write_text('{"configs": []}')
        (run / "work.json").write_text(json.dumps({"work": str(work)}))
        os.utime(run / "configs.json", (1000 + i, 1000 + i))
    (BASE / "user.toml").write_text(f'[paths]\nroot = "{root}"\n')
    return work, root / "results" / "fab-0"


def t_settings(fails: list) -> None:
    work, runs = made_up()

    def current(*args, **kw) -> tuple[str, str, int]:
        r = fabtest("use", "--json", *args, **kw)
        d = json.loads(r.stdout) if r.returncode == 0 else {}
        return d.get("current"), d.get("from"), r.returncode

    if current(cwd=work)[:2] != ("c", "latest"):
        fails.append("run: the one whose configs changed last")
    if current(cwd=BASE)[2] != 3 or "fabtest init" not in fabtest("status").stderr:
        fails.append("no project at or above the directory: exit 3, says what to do")
    if current("-C", work)[:2] != ("c", "latest") or current(env={"FABTEST_DIR": str(work)})[0] != "c":
        fails.append("-C DIR and $FABTEST_DIR")
    if current(cwd=runs / "b")[:2] != ("b", "current directory"):
        fails.append("run: the run directory the command is started in")
    if current("-r", "a", cwd=runs / "b")[:2] != ("a", "flag"):
        fails.append("run: -r over the directory")
    if current(cwd=work, env={"FABTEST_RUN": "a"})[:2] != ("a", "env FABTEST_RUN"):
        fails.append("run: $FABTEST_RUN")
    if fabtest("use", "b", cwd=work).returncode or current(cwd=work)[:2] != ("b", "current"):
        fails.append("fabtest use NAME: the current run")
    if current(cwd=work, env={"FABTEST_RUN": "a"})[0] != "a" or current("-r", "c", cwd=work)[0] != "c":
        fails.append("run: -r and $FABTEST_RUN over the current run")
    r = fabtest("status", "--json", "-C", work)
    if r.returncode or json.loads(r.stdout).get("current") != "b" or json.loads(r.stdout).get("runs") != ["a", "b", "c"]:
        fails.append(f"status --json: {r.stdout[-300:]}{r.stderr[-300:]}")
    if fabtest("use", "nope", cwd=work).returncode != 3:
        fails.append("fabtest use: a run that does not exist is exit 3")
    (runs / ".current").write_text("gone\n")
    if current(cwd=work)[2] != 3:
        fails.append("a current run that does not exist: exit 3, no other run taken")
    if fabtest("use", "--clear", cwd=work).returncode or current(cwd=work)[:2] != ("c", "latest"):
        fails.append("fabtest use --clear")
    shutil.rmtree(runs / "a")
    shutil.rmtree(runs / "b")
    if current(cwd=work)[:2] != ("c", "only run"):
        fails.append("run: the only run")

    def root(*args, **kw) -> tuple[str, str]:
        r = fabtest("config", "--json", *args, **kw)
        d = json.loads(r.stdout)["root"] if r.returncode == 0 else {}
        return d.get("value"), d.get("from")

    if root()[0] != str(BASE / "root") or "user.toml" not in root()[1]:
        fails.append("root: the user file")
    other = BASE / "other"
    other.mkdir()
    if root(cwd=other, env={"FABTEST_ROOT": "rel"}) != (str(other / "rel"), "env FABTEST_ROOT"):
        fails.append("root: $FABTEST_ROOT over the user file, relative to the current directory")
    (BASE / "user.toml").write_text('[paths]\nroot = "here"\n')
    if root(cwd=other)[0] != str(BASE / "here"):
        fails.append("root: a relative path in a file is relative to the file")
    (BASE / "user.toml").write_text('[paths]\nrot = "x"\n')
    r = fabtest("config")
    if r.returncode == 0 or "paths.rot" not in r.stderr:
        fails.append("user file: an unknown key is refused")
    (BASE / "user.toml").write_text(f'[paths]\nroot = "{BASE / "root"}"\n')


def t_parser(fails: list) -> None:
    from fabtest import cli
    ap = cli.parser()

    def ns(*argv) -> dict:
        import contextlib
        import io
        with contextlib.redirect_stderr(io.StringIO()) as err:
            d = vars(ap.parse_args([str(a) for a in argv]))
        d["_warned"] = bool(err.getvalue())
        return d

    pairs = [   # (fabtest 0.1, now): the same values, and the old one says so
        (("faultsim", "--configs-from", "x.json"), ("sim", "--from", "x.json")),
        (("compact", "--configs", 4, "--to", "n"), ("compact", "--keep", 4, "--as", "n")),
        (("pack", "--to", "n"), ("pack", "--as", "n")),
        (("tail", "--to", 48, "--name", "h"), ("tail", "--total", 48, "--as", "h")),
        (("run", "--configs", 8), ("run", "--total", 8)),
        (("memtest", "--seed", 3), ("memtest", "--pnr-seed", 3)),
        (("export", "--configs-from", "x.json"), ("export", "--from", "x.json")),
    ]
    for old, new in pairs:
        a, b = ns(*old), ns(*new)
        if not a.pop("_warned") or b.pop("_warned") or {**a, "cmd": 0} != {**b, "cmd": 0}:
            fails.append(f"{' '.join(map(str, old))} = {' '.join(map(str, new))}")
    if ns("-r", "x", "-j", 3, "route")["run"] != "x" or ns("route", "-r", "x", "-j", 3)["jobs"] != 3:
        fails.append("-r / -j before and after the command")
    if cli._opts(["a=1,b", "c=x"]) != {"a": 1, "b": 1, "c": "x"}:
        fails.append("--opt: comma lists")
    for bad in (("compact", "--keep", 2, "--target", 9), ("route", "--conf", 2), ("nosuch",)):
        try:
            ns(*bad)
            fails.append(f"{' '.join(map(str, bad))}: refused")
        except SystemExit as e:
            if e.code != 2:
                fails.append(f"{bad[0]}: a usage error is exit 2")
    r = fabtest("--help")
    if r.returncode or any(f"    {c} " not in r.stdout for c in ("run", "sim (faultsim)", "check", "prove", "use", "shell")) \
            or any(c in r.stdout for c in ("bitgen-check", "xreport", "clockcheck")):
        fails.append("--help: the commands of now, not those of fabtest 0.1")
    for c in cli.OLD:
        if fabtest(c, "--help").returncode:
            fails.append(f"{c} --help (fabtest 0.1)")


def t_refused(fails: list) -> None:
    """Options that would be ignored, files that are not there: the exit status, nothing made."""
    work = BASE / "root" / "build" / "fabtest" / "fab-0"
    runs = BASE / "root" / "results" / "fab-0"
    before = (runs / "c" / "configs.json").read_bytes()
    r = fabtest("route", "-r", "c", "--configs", 1, cwd=work)
    if r.returncode != 3 or "holds configs" not in r.stderr:
        fails.append(f"route on a run with configs: exit 3 ({r.returncode}: {r.stderr[-200:]})")
    from argparse import Namespace
    from fabtest import cli, paths
    from fabtest.settings import Settings
    keep, paths.RESULTS = paths.RESULTS, BASE / "root" / "results"
    for want, name, src in ((3, "nope", None), (2, "new", BASE / "nofile.json")):
        try:
            cli._run(Namespace(configs_from=src), Settings({"run": name}, str(work)), work, create=bool(src))
            fails.append(f"run {name}: refused")
        except SystemExit as e:
            if getattr(e, "status", None) != want:
                fails.append(f"run {name}: exit {want}")
    paths.RESULTS = keep
    if (runs / "c" / "configs.json").read_bytes() != before or (runs / "new").exists():
        fails.append("a refused command changes no run and makes none")
    from types import SimpleNamespace
    cfg = SimpleNamespace(cfg={"transition": {"clocking": "burst", "burst": "2,3"}})
    for model, how, burst in (("stuck", "free", None), ("transition", "free", "4,5")):
        try:
            cli._program(Namespace(model=model, clocking=how, burst=burst), cfg)
            fails.append(f"--model {model} --clocking {how} --burst {burst}: refused")
        except SystemExit as e:
            if getattr(e, "status", None) != 2:
                fails.append("--clocking: a usage error is exit 2")
    if any(map(cli._yes, ("0", 0, "", None, "no", "off", "false"))) or not all(map(cli._yes, ("1", 1, True, "yes"))):
        fails.append("set_db quiet 0 is off")


def t_roots(fails: list) -> None:
    """Two projects in one session, each with its own root."""
    from fabtest import paths
    from fabtest.settings import Settings
    keep = {k: os.environ.pop(k, None) for k in ("FABTEST_ROOT", "FABTEST_RESULTS", "FABTEST_CONFIG")}
    os.environ["FABTEST_CONFIG"] = str(BASE / "none.toml")
    work = paths.WORK
    try:
        got = []
        for name in ("p1", "p2", "p3"):
            (BASE / name).mkdir()
            (BASE / name / "fabric.csv").write_text("")
            if name != "p3":
                (BASE / name / "fabtest.toml").write_text(f'[paths]\nroot = "{BASE / name / "data"}"\n')
            Settings({}, str(BASE / name))
            got.append(paths.WORK)
        want = [BASE / n / "data" / "build" / "fabtest" for n in ("p1", "p2")] + [work]
        if got != want or "FABTEST_ROOT" in os.environ:
            fails.append(f"root: each project its own ({got})")
    finally:
        for k, v in keep.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v


def t_shell(fails: list) -> None:
    try:
        import tkinter  # noqa: F401
    except ImportError:
        print("  shell: not tested (no tkinter)")
        return
    work = BASE / "root" / "build" / "fabtest" / "fab-0"
    f = BASE / "flow.tcl"
    f.write_text(f"set_db project {work}\nset_db run c\nputs \"run [get_db run] [dict get [use] current]\"\n"
                 "if {[catch {use nope} msg]} { puts \"caught: $msg\" }\n"
                 "puts [info patchlevel]\nuse gone\nputs not-reached\n")
    r = fabtest("-f", f)
    if r.returncode != 3 or "run c c" not in r.stdout or "caught: fabtest use: no run nope" not in r.stdout \
            or "not-reached" in r.stdout or "flow.tcl\" line 6" not in r.stderr:
        fails.append(f"script: values, catch, stops at the failing line with its status ({r.returncode}: "
                     f"{r.stdout[-300:]}{r.stderr[-300:]})")
    f.write_text("puts HELLO\n")
    if fabtest("-f", f, "shell", stdin="").stdout.strip() != "HELLO":
        fails.append("fabtest -f FILE shell runs the file")
    r = fabtest("shell", stdin=f"set_db project {work}\nset_db bogus 1\nputs [dict get [status] current]\n")
    if r.returncode or "NAME one of" not in r.stderr or r.stdout.strip().splitlines()[-1] != "c":
        fails.append(f"prompt: an error does not end the session ({r.stdout[-200:]}{r.stderr[-200:]})")
    if (work.parents[2] / "results" / "fab-0" / ".current").exists():
        fails.append("the session's settings are not written anywhere")


def t_f1(fails: list, w: Path) -> None:
    """route --suite = the same options as flags; a script = the commands one by one."""
    env = {"FABTEST_RESULTS": str(BASE / "f1")}
    suite = BASE / "t.toml"
    suite.write_text(SUITE)
    r1 = fabtest("route", w, "--run", "flags", "--configs", 2, "--sr-pulse", "--mem-init", "--opt", "chainvar=31",
                 "--opt", "jitter=5", "--jobs", 2, env=env)
    r2 = fabtest("-C", w, "route", "-r", "suite", "--configs", 2, "--suite", suite, "-j", 2, env=env)
    f = BASE / "f1.tcl"
    f.write_text(f"set_db project {w}\nset_db suite {suite}\nset_db run tcl\nset_db jobs 2\nroute --configs 2\n"
                 "set r [sim --sample 200 --drop]\nputs \"coverage [dict get $r coverage]\"\n")
    r3 = fabtest("-f", f, env=env)
    r4 = fabtest("-C", w, "sim", "-r", "suite", "--sample", 200, "--drop", "-j", 2, env=env)
    for r in (r1, r2, r3, r4):
        if r.returncode:
            fails.append(f"F1: {(r.stdout + r.stderr)[-800:]}")
            return
    cfg = {n: json.loads((BASE / "f1" / w.name / n / "configs.json").read_text()) for n in ("flags", "suite", "tcl")}
    if not (cfg["flags"]["configs"] == cfg["suite"]["configs"] == cfg["tcl"]["configs"]) or \
            cfg["flags"]["passes"] != cfg["suite"]["passes"]:
        fails.append("F1: route --suite, the same options as flags and a script give the same configs")
    if "is not needed any more" not in r1.stderr or "is not needed" in r2.stderr:
        fails.append("F1: the work dir argument works and says what replaces it")
    cov = [ln for ln in r4.stdout.splitlines() if ln.strip().startswith("all ")]
    if not cov or f"coverage {float(cov[0].split()[3].rstrip('%'))}" not in r3.stdout:
        fails.append(f"F1: the script's coverage is the command's ({r3.stdout[-200:]} / {cov})")
    if "fabtest: run" in r4.stdout or "fabtest: run" not in r4.stderr or not r4.stdout.startswith("fabtest report"):
        fails.append("F1: the result on stdout, progress on stderr")
    r = fabtest("-C", w, "sim", "-r", "suite", "--sample", 200, "--drop", "-j", 2, "-q", "--json", env=env)
    if r.returncode or r.stderr.strip() or json.loads(r.stdout).get("coverage") is None:
        fails.append(f"F1: -q --json ({r.stderr[-300:]})")
    r = fabtest("-C", w, "route", "-r", "suite", "--extend", "--configs", 1, "--opt", "en=1", "-j", 2, env=env)
    ps = json.loads((BASE / "f1" / w.name / "suite" / "configs.json").read_text())["passes"]
    if r.returncode or ps[-1]["opts"] != {"chainvar": 31, "jitter": 5, "en": 1}:
        fails.append(f"F1: route --extend --opt: over the suite the run was routed with ({ps[-1]})")


def main() -> None:
    args = sys.argv[1:]
    opt = {k: args[i + 1] for i, k in enumerate(args) if k == "--work" and i + 1 < len(args)}
    shutil.rmtree(BASE, ignore_errors=True)
    BASE.mkdir(parents=True)
    fails: list = []
    t_settings(fails)
    t_parser(fails)
    t_refused(fails)
    t_roots(fails)
    t_shell(fails)
    works = [Path(opt["--work"])] if "--work" in opt else sorted((ROOT / "build" / "fabtest").glob("F1-*"))
    works = [w for w in works if (w / "spec.json").exists() and (w / "synth" / "netlist.json").exists()]
    if works:
        t_f1(fails, works[0])
    else:
        print("  F1 part: not run (no F1 work dir: tests/fabrics/test_fabrics.py F1 makes one)")
    for f in fails:
        print("  FAIL " + f)
    print(f"test_front: {'pass' if not fails else 'FAIL'} ({len(fails)} failures)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
