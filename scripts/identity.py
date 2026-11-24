#!/usr/bin/env python3
"""Identity gate: 24 F1 configs routed default, --sr-pulse and --mem-init must give the stored
configs.json (sha1 in scripts/identity_ref.json). Run it before every commit that touches
shared code: with no new option the router's output must not change.

  python3 scripts/identity.py [--python] [--only plain,srp,mi] [--work build/fabtest/F1-<hash>]
                              [--write]

Each route runs in its own process (fab_router.SR_PULSE / MEM_INIT / OPTS are module globals
that are never reset) into build/tests/identity_<native|python>/ (FABTEST_RESULTS), not
results/. --python: the pure-Python router (FABTEST_NATIVE=0), compared with its own
reference. --write: store the shas of this run as the reference (only after an intended,
verified change of the router's output). Exit 0: every sha matches; 1: a mismatch or a
failed route; 77: no F1 work dir (or no reference for it).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REF = Path(__file__).resolve().parent / "identity_ref.json"
SKIP = 77
VARIANTS = {"plain": [], "srp": ["--sr-pulse"], "mi": ["--mem-init"]}
N_CONFIGS = 24


def route(work: Path, base: Path, name: str, flags: list, native: bool) -> tuple[Path | None, float, str]:
    env = dict(os.environ, FABTEST_NATIVE="1" if native else "0", FABTEST_RESULTS=str(base))
    t0 = time.time()
    r = subprocess.run([str(ROOT / "scripts" / "fabtest"), "route", str(work), "--configs", str(N_CONFIGS),
                        "--run", name, *flags], capture_output=True, text=True, env=env)
    out = base / work.name / name / "configs.json"
    if r.returncode != 0 or not out.exists():
        return None, time.time() - t0, (r.stdout + r.stderr)[-2000:]
    return out, time.time() - t0, ""


def main() -> int:
    args = sys.argv[1:]
    opt = {k: args[i + 1] for i, k in enumerate(args) if k in ("--only", "--work") and i + 1 < len(args)}
    native = "--python" not in args
    mode = "native" if native else "python"
    only = [v for v in opt.get("--only", ",".join(VARIANTS)).split(",") if v]
    bad = [v for v in only if v not in VARIANTS]
    if bad:
        print(f"identity: unknown variant {', '.join(bad)} (plain, srp, mi)")
        return 1
    works = [Path(opt["--work"])] if "--work" in opt else sorted((ROOT / "build" / "fabtest").glob("F1-*"))
    works = [w for w in works if (w / "spec.json").exists() and (w / "synth" / "netlist.json").exists()]
    if not works:
        print("identity: SKIP (no F1 work dir: tests/fabrics/test_fabrics.py F1 makes one)")
        return SKIP
    work = works[0]
    ref = json.loads(REF.read_text()) if REF.exists() else {}
    want = ref.get(work.name, {}).get(mode, {})
    if not want and "--write" not in args:
        print(f"identity: SKIP (no {mode} reference for {work.name} in {REF})")
        return SKIP
    base = ROOT / "build" / "tests" / f"identity_{mode}"
    if base.exists():
        shutil.rmtree(base)
    got, fail = {}, 0
    for v in only:
        out, dt, err = route(work, base, v, VARIANTS[v], native)
        if out is None:
            print(f"  {v:5s} route FAILED ({dt:.0f} s)\n{err}")
            fail = 1
            continue
        got[v] = hashlib.sha1(out.read_bytes()).hexdigest()
        if "--write" in args:
            st = "written"
        elif v not in want:
            st = "no reference"
            fail = 1
        else:
            st = "ok" if got[v] == want[v] else f"MISMATCH (reference {want[v]})"
            fail |= got[v] != want[v]
        print(f"  {v:5s} {' '.join(VARIANTS[v]) or 'default':10s} {got[v]}  {st}  ({dt:.0f} s)", flush=True)
    if "--write" in args and not fail:
        ref.setdefault(work.name, {})[mode] = {**want, **got}
        REF.write_text(json.dumps(ref, indent=1, sort_keys=True) + "\n")
        print(f"identity: reference written to {REF}")
        return 0
    print(f"identity ({mode}, {work.name}, {N_CONFIGS} configs): {'FAIL' if fail else 'pass'}")
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
