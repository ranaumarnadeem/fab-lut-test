#!/usr/bin/env python3
"""T5's per-config route state (observe.py: jitter, novel) in T2's carry configs (lutmodes:
the carry graph of graph_for, the second seed of carry_auto) on the F1 validation fabric.

  python3 tests/patterns/carrystate_check.py [--configs 4] [--work build/fabtest/F1-<hash>]

Routes --configs configs from idx0 2 (config 3 is a carry config) with --mem-init and the full
stack (T4 meminit=3 srfix rffix rfinit=2, T2 en=4 enoff=2 carry=4 enfix=1 carrylate=2, T5
chainvar=31 jitter=5 novel=40 novelf=1) into build/tests/carrystate/ (not results/), each in its
own process, and checks:
1. native == Python;
2. "force": every carry config seeded again by carry_auto (its pin fails forced to 1; F1 has
   none, so the early seed is kept and seeded once more): configs equal to the plain route,
   native and Python (the jitter and novelty costs are carried to the new seed);
3. "force" with lutmodes.keep_state disabled: the Python route differs (the state the merge
   carries is really used there);
4. the novelty counts a carry config sees are those of the configs kept before it (observe.
   share_state), and with share_state disabled they are 0 and the route differs;
5. without jitter / novel the carry config differs (the T5 options act in carry configs).
SKIP (77) when no F1 work dir is there.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from common import ROOT, SKIP, TEST_RUNS  # noqa: E402

T4 = ["meminit=3", "srfix=1", "rffix=1", "rfinit=2"]
T2 = ["en=4", "enoff=2", "carry=4", "enfix=1", "carrylate=2"]
T5 = ["chainvar=31", "jitter=5", "novel=40", "novelf=1"]
IDX0 = 2


def child(mode: str, rec: str, argv: list) -> None:
    """One route in this process, with the patches of mode (comma separated)."""
    from fabtest import cli
    from fabtest.patterns.config import lutmodes, observe
    modes = set(mode.split(","))
    if "force" in modes:
        pins = lutmodes.after_pins

        def after_pins(cfg, bias, fails=0):
            pins(cfg, bias, fails)
            if getattr(cfg.g, "t2_carry", False):
                cfg.t2_pinfails = max(cfg.t2_pinfails, 1)
        lutmodes.after_pins = after_pins
    if "nokeep" in modes:
        lutmodes.keep_state = lambda src, dst: None
    if "noshare" in modes:
        observe.share_state = lambda g0, g: None
    seen = []
    nov = observe.set_novel

    def set_novel(g, cfg):
        seen.append({"bias": cfg.bias, "carry": bool(getattr(g, "t2_carry", False)), "n": observe._nov(g)["n"]})
        return nov(g, cfg)
    observe.set_novel = set_novel
    try:
        cli.main(argv)
    finally:
        Path(rec).write_text(json.dumps(seen))


def route(work: Path, base: Path, name: str, n: int, native: bool, opts: list, mode: str = "plain"):
    env = dict(os.environ, FABTEST_NATIVE="1" if native else "0", FABTEST_RESULTS=str(base),
               PYTHONPATH=str(ROOT / "src") + os.pathsep + os.environ.get("PYTHONPATH", ""))
    rec = base / f"{name}.novel.json"
    extra = [x for o in [*opts, f"idx0={IDX0}"] for x in ("--opt", o)]
    argv = ["route", str(work), "--configs", str(n), "--run", name, "--mem-init", *extra]
    base.mkdir(parents=True, exist_ok=True)
    r = subprocess.run([sys.executable, __file__, "--child", mode, str(rec), *argv], capture_output=True, text=True,
                       env=env)
    if r.returncode != 0:
        print((r.stdout + r.stderr)[-2500:])
        raise SystemExit(f"carrystate_check: route {name} failed")
    d = json.loads((base / work.name / name / "configs.json").read_bytes())
    return d["configs"], json.loads(rec.read_text())


def main() -> None:
    args = sys.argv[1:]
    if args and args[0] == "--child":
        child(args[1], args[2], args[3:])
        return
    opt = {k: args[i + 1] for i, k in enumerate(args) if k in ("--configs", "--work") and i + 1 < len(args)}
    n = int(opt.get("--configs", 4))
    works = [Path(opt["--work"])] if "--work" in opt else sorted((ROOT / "build" / "fabtest").glob("F1-*"))
    works = [w for w in works if (w / "spec.json").exists() and (w / "synth" / "netlist.json").exists()]
    if not works:
        print("carrystate_check: SKIP (no F1 work dir: tests/fabrics/test_fabrics.py F1 makes one)")
        sys.exit(SKIP)
    work = works[0]
    base = TEST_RUNS / "carrystate"
    if base.exists():
        shutil.rmtree(base)
    stack = T4 + T2 + T5
    carry = [j for j in range(n) if (IDX0 + j) % 4 == 3]
    ok = True

    def check(cond: bool, what: str) -> None:
        nonlocal ok
        ok &= cond
        print(f"  {'ok  ' if cond else 'FAIL'} {what}")
    nat, rec = route(work, base, "stack_native", n, True, stack)
    py, _ = route(work, base, "stack_python", n, False, stack)
    check(nat == py, f"full stack, {n} configs from idx0 {IDX0} (carry configs {carry}): native == Python")
    for native in (True, False):
        e = "native" if native else "Python"
        f, _ = route(work, base, f"force_{e}", n, native, stack, "force")
        check(f == nat, f"carry_auto second seed forced in every carry config ({e}): configs == the plain route")
    f, _ = route(work, base, "force_nokeep_python", n, False, stack, "force,nokeep")
    d = [j for j in range(n) if f[j] != nat[j]]
    check(bool(d) and set(carry) <= set(d),
          f"forced, keep_state off (Python): configs {d} differ (the carried jitter / novelty costs act)")
    want = [{"bias": IDX0 + j, "carry": j in carry, "n": j} for j in range(n)]
    check(rec == want, f"novelty counts seen per config (bias, carry graph, configs counted): "
                       f"{[(r['bias'], r['carry'], r['n']) for r in rec]}")
    s, srec = route(work, base, "noshare_native", n, True, stack, "noshare")
    d = [j for j in range(n) if s[j] != nat[j]]
    zero = all(r["n"] == 0 for r in srec if r["carry"])
    check(zero and bool(d) and d[0] == carry[0],
          f"share_state off: carry configs see 0 counted configs ({zero}), configs {d} differ")
    for name, drop in (("nojit", "jitter=5"), ("nonovel", "novel=40")):
        x, _ = route(work, base, f"{name}_native", n, True, [o for o in stack if o != drop])
        check(all(x[j] != nat[j] for j in carry), f"without {drop}: the carry configs {carry} differ")
    print(f"carrystate_check: {'pass' if ok else 'FAIL'}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
