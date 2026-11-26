#!/usr/bin/env python3
"""The observation levers of patterns/config/observe.py (route --opt chainvar / jitter / ofill /
reobs / loopedges / order / novel / fillnovel / bestof): the native router and the pure-Python one (FABTEST_NATIVE=0) give
the same configs.json, on the F1 validation fabric, and every option changes the route.

  python3 tests/patterns/observe_check.py [--configs 4] [--work build/fabtest/F1-<hash>]

Each route runs in its own process (the router options are module globals), with --mem-init,
into build/tests/observe/ (not results/). SKIP (77) when no F1 work dir is there.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from common import ROOT, SKIP, TEST_RUNS  # noqa: E402

ARMS = {
    "chain_jit": ["chainvar=15", "jitter=5"],
    "fill_cover": ["ofill=2", "reobs=1", "order=1", "rlog=1"],
    "loop": ["loopedges=1", "chainvar=7"],
    # chain_block_x: hash knobs, pad rotation, cuts, snake / columns, tile permutation
    "chain_xh": ["chainvar=2015", "jitter=5"],
    # schedule knobs, row permutation
    "chain_xs": ["chainvar=2095", "jitter=5"],
    "novel": ["chainvar=15", "jitter=5", "novel=5"],
    "novel_mux": ["chainvar=15", "novel=10", "novelf=1", "novelk=1", "fillnovel=1"],
    "bestof": ["chainvar=15", "jitter=5", "bestof=2", "novel=5", "novelf=2"],
    # both arms together: hash chain shapes with novelty and best-of candidates
    "x_novel_bestof": ["chainvar=31", "jitter=5", "novel=40", "novelf=1", "bestof=2"],
}
# chainvar 4096 forces chain_block_x with the T5 knobs: its configs must equal chain_jit's
SAME = ("chain_jit", ["chainvar=4111", "jitter=5"])


def route(work: Path, base: Path, name: str, n: int, native: bool, opts: list) -> bytes:
    env = dict(os.environ, FABTEST_NATIVE="1" if native else "0", FABTEST_RESULTS=str(base))
    extra = [x for o in opts for x in ("--opt", o)]
    r = subprocess.run([str(ROOT / "scripts" / "fabtest"), "route", str(work), "--configs", str(n),
                        "--run", name, "--mem-init", *extra], capture_output=True, text=True, env=env)
    if r.returncode != 0:
        print((r.stdout + r.stderr)[-2500:])
        raise SystemExit(f"observe_check: route {name} failed")
    return (base / work.name / name / "configs.json").read_bytes()


def main() -> None:
    args = sys.argv[1:]
    opt = {k: args[i + 1] for i, k in enumerate(args) if k in ("--configs", "--work") and i + 1 < len(args)}
    n = int(opt.get("--configs", 4))
    works = [Path(opt["--work"])] if "--work" in opt else sorted((ROOT / "build" / "fabtest").glob("F1-*"))
    works = [w for w in works if (w / "spec.json").exists() and (w / "synth" / "netlist.json").exists()]
    if not works:
        print("observe_check: SKIP (no F1 work dir: tests/fabrics/test_fabrics.py F1 makes one)")
        sys.exit(SKIP)
    work = works[0]
    base = TEST_RUNS / "observe"
    if base.exists():
        shutil.rmtree(base)
    import json
    off = json.loads(route(work, base, "off", n, True, []))["configs"]
    ok = True
    for name, opts in ARMS.items():
        a = route(work, base, f"{name}_native", n, True, opts)
        b = route(work, base, f"{name}_python", n, False, opts)
        changed = sum(x != y for x, y in zip(json.loads(a)["configs"], off))
        same = a == b
        ok &= same and changed > 0
        print(f"  {name} ({' '.join(opts)}): native {'==' if same else '!='} Python; "
              f"{changed} of {len(off)} configs differ from the default route")
        if name == SAME[0]:
            x = json.loads(route(work, base, "chain_x4096", n, True, SAME[1]))["configs"]
            eq = x == json.loads(a)["configs"]
            ok &= eq
            print(f"  {' '.join(SAME[1])}: configs {'==' if eq else '!='} {name}'s (chain_block_x refactor)")
    print(f"observe_check: {'pass' if ok else 'FAIL'}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
