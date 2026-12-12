#!/usr/bin/env python3
"""A suite with a tail step (pipeline._route_stages) gives the configs of the commands one by
one, on the F1 validation fabric:

  route --configs 4 (options), faultsim --drop (the tail's sample), tail --mode pack --to 6,
  route --extend --configs 2 (options)

against the suite file of the same steps. Then route_suite again: up to date; with the last
stage not done (a restart after the tail): only that stage is routed again, same configs;
and another suite on those stages: refused, the stages kept.

  python3 tests/cli/test_suite_tail.py [--work build/fabtest/F1-<hash>]

Each side runs in its own process (the router options are module globals), into
build/tests/suite_tail/ (not results/). SKIP (77) when no F1 work dir is there.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import ROOT, SKIP, TEST_RUNS  # noqa: E402

BASE = TEST_RUNS / "suite_tail"
OPTS = ["--opt", "chainvar=31", "--opt", "jitter=5"]
SUITE = """name = "t"
sr_pulse = true
mem_init = true
[opts]
chainvar = 31
jitter = 5
[[pass]]
configs = 4
[[pass]]
configs = 2
tail = "pack"
round = 2
kinds = ["mux", "carry"]
sample = 300
seed = 3
[[pass]]
configs = 2
"""
STAGED = """import sys
from pathlib import Path
from fabtest import config, pipeline, spec as specmod
w = Path(sys.argv[1])
run = pipeline.run_dir(w, "s", create=True)
pipeline.route_suite(specmod.load(w), run, config.suite(sys.argv[2])["passes"], work=w, jobs=2)
"""


def call(*args) -> subprocess.CompletedProcess:
    """A command (scripts/fabtest, or python3 with src/ on the path as it uses) into BASE."""
    pp = os.environ.get("PYTHONPATH")
    env = dict(os.environ, FABTEST_RESULTS=str(BASE), PYTHONPATH=f"{ROOT / 'src'}{':' + pp if pp else ''}")
    return subprocess.run([*map(str, args)], capture_output=True, text=True, env=env)


def sh(*args) -> str:
    r = call(*args)
    if r.returncode != 0:
        print((r.stdout + r.stderr)[-2500:])
        raise SystemExit(f"test_suite_tail: {' '.join(map(str, args[:3]))} failed")
    return r.stdout


def main() -> None:
    args = sys.argv[1:]
    opt = {k: args[i + 1] for i, k in enumerate(args) if k == "--work" and i + 1 < len(args)}
    works = [Path(opt["--work"])] if "--work" in opt else sorted((ROOT / "build" / "fabtest").glob("F1-*"))
    works = [w for w in works if (w / "spec.json").exists() and (w / "synth" / "netlist.json").exists()]
    if not works:
        print("test_suite_tail: SKIP (no F1 work dir: tests/fabrics/test_fabrics.py F1 makes one)")
        sys.exit(SKIP)
    w = works[0]
    shutil.rmtree(BASE, ignore_errors=True)
    BASE.mkdir(parents=True)
    fab = ROOT / "scripts" / "fabtest"
    sh(fab, "route", w, "--run", "m", "--configs", 4, "--sr-pulse", "--mem-init", *OPTS)
    sh(fab, "faultsim", w, "--run", "m", "--drop", "--sample", 300, "--seed", 3, "--jobs", 2)
    sh(fab, "tail", w, "--run", "m", "--to", 6, "--round", 2, "--mode", "pack", "--kinds", "mux,carry",
       "--name", "m_t", "--jobs", 2)
    sh(fab, "route", w, "--run", "m_t", "--extend", "--configs", 2, "--sr-pulse", "--mem-init", *OPTS)
    suite = BASE / "t.toml"
    suite.write_text(SUITE)
    staged = BASE / "staged.py"
    staged.write_text(STAGED)
    runs = BASE / w.name
    want = json.loads((runs / "m_t" / "configs.json").read_text())["configs"]
    fails = []

    def staged_run() -> tuple[str, list, bytes]:
        out = sh("python3", staged, w, suite)
        f = runs / "s" / "configs.json"
        return out, json.loads(f.read_text())["configs"], f.read_bytes()

    _, got, raw = staged_run()
    if got != want:
        fails.append(f"staged suite: {len(got)} configs, the commands {len(want)}; "
                     f"{sum(a != b for a, b in zip(got, want))} differ")
    out, _, raw2 = staged_run()
    if "is up to date" not in out or raw2 != raw:
        fails.append("staged suite again: up to date, configs.json unchanged")
    sf = runs / "s" / "suite" / "stages.json"
    st = json.loads(sf.read_text())
    sf.write_text(json.dumps({**st, "done": 2}))   # a restart after the tail
    (runs / "s" / "configs.json").unlink()
    out, got3, _ = staged_run()
    if got3 != want or "fabtest tail" in out or f"fabtest route: {len(want)} configs" not in out:
        fails.append("staged suite after the tail stage: only the last stage routed again, same configs")
    (runs / "s" / "configs.json").unlink()   # interrupted, then another recipe: refused, stages kept
    suite.write_text(SUITE.replace("seed = 3", "seed = 4"))
    r = call("python3", staged, w, suite)
    if r.returncode == 0 or "another recipe" not in r.stdout + r.stderr or not sf.exists():
        fails.append("staged suite with another recipe on the stages of one: refused, the stages kept")
    for f in fails:
        print("  FAIL " + f)
    print(f"test_suite_tail: {'pass' if not fails else 'FAIL'} ({w.name}, {len(want)} configs, "
          f"{len(fails)} failures)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
