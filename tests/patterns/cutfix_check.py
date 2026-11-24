#!/usr/bin/env python3
"""route --opt cutfix=1 (routes do not enter cut nets): the native router and the pure-Python
one (FABTEST_NATIVE=0) give the same configs.json, on the F1 validation fabric.

  python3 tests/patterns/cutfix_check.py [--configs 4] [--work build/fabtest/F1-<hash>] [--plain]

Each route runs in its own process (the router options are module globals), with --mem-init
unless --plain, into build/tests/cutfix/ (not results/). Also says how many of the configs
cutfix changes against the native route without it. SKIP (77) when no F1 work dir is there.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from common import ROOT, SKIP, TEST_RUNS  # noqa: E402


def route(work: Path, base: Path, name: str, n: int, native: bool, extra: list) -> Path:
    env = dict(os.environ, FABTEST_NATIVE="1" if native else "0", FABTEST_RESULTS=str(base))
    r = subprocess.run([str(ROOT / "scripts" / "fabtest"), "route", str(work), "--configs", str(n),
                        "--run", name, *extra], capture_output=True, text=True, env=env)
    if r.returncode != 0:
        print((r.stdout + r.stderr)[-2500:])
        raise SystemExit(f"cutfix_check: route {name} failed")
    return base / work.name / name / "configs.json"


def main() -> None:
    args = sys.argv[1:]
    opt = {k: args[i + 1] for i, k in enumerate(args) if k in ("--configs", "--work") and i + 1 < len(args)}
    n = int(opt.get("--configs", 4))
    works = [Path(opt["--work"])] if "--work" in opt else sorted((ROOT / "build" / "fabtest").glob("F1-*"))
    works = [w for w in works if (w / "spec.json").exists() and (w / "synth" / "netlist.json").exists()]
    if not works:
        print("cutfix_check: SKIP (no F1 work dir: tests/fabrics/test_fabrics.py F1 makes one)")
        sys.exit(SKIP)
    work = works[0]
    base = TEST_RUNS / "cutfix"
    if base.exists():
        shutil.rmtree(base)
    extra = [] if "--plain" in args else ["--mem-init"]
    a = route(work, base, "native", n, True, [*extra, "--opt", "cutfix=1"])
    b = route(work, base, "python", n, False, [*extra, "--opt", "cutfix=1"])
    c = route(work, base, "native_off", n, True, extra)
    import json
    da, dc = json.loads(a.read_text()), json.loads(c.read_text())
    changed = sum(x != y for x, y in zip(da["configs"], dc["configs"])) + abs(len(da["configs"]) - len(dc["configs"]))
    sha = {k: hashlib.sha1(p.read_bytes()).hexdigest() for k, p in (("native", a), ("python", b))}
    same = a.read_bytes() == b.read_bytes()
    print(f"  {work.name}, {n} configs{' --mem-init' if extra else ''} --opt cutfix=1: native {sha['native'][:12]}, "
          f"python {sha['python'][:12]}; cutfix changes {changed} of {len(dc['configs'])} configs "
          f"(items shown {dc['items']['shown']} -> {da['items']['shown']})")
    print(f"cutfix_check: {'pass' if same else 'FAIL (native and Python configs differ)'}")
    sys.exit(0 if same else 1)


if __name__ == "__main__":
    main()
