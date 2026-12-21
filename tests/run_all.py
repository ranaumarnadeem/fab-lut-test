#!/usr/bin/env python3
"""All fabtest tests on the demo fabric.

  python3 tests/run_all.py            quick: spec, R0, model (2 configs per set), CLI, safety
                                      rules, export + bit_gen (2 configs), cfgtest (build,
                                      fault-free), SAT, the kernel against an oracle, the
                                      power-up rules; about 10 min
  python3 tests/run_all.py --full     also R1 (stored 50k-fault run, local), model on all 96
                                      configs, Icarus replay (2 configs), R2 routing, the
                                      validation fabrics F1 / F2 end to end, `fabtest run` on the
                                      demo (2 configs), cfgtest on every fault; about 2 h
  python3 tests/run_all.py --ci       the tests that need no FABulous project, no yosys and no
                                      local data (CI on every push: .github/workflows/ci.yml)
  python3 tests/run_all.py NAME ...   only these (names below; r2_python: R2 without the
                                      native module)
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

T = Path(__file__).resolve().parent
SKIP = 77   # tests/common.py: a test that could not run (missing local data)
QUICK = {
    "spec": [T / "model" / "test_spec_demo.py"],
    "r0": [T / "patterns" / "regress_demo.py", "--level", "R0"],
    "model": [T / "model" / "test_model_demo.py", "--quick"],
    "vectors": [T / "model" / "test_vectors.py"],
    "fgrade": [T / "model" / "test_fgrade.py"],
    "wioreg": [T / "model" / "test_wioreg.py"],
    "rfproto": [T / "patterns" / "test_rfproto.py"],
    "brproto": [T / "patterns" / "test_brproto.py"],
    "stall": [T / "patterns" / "test_route_stall.py"],
    "cli": [T / "cli" / "test_cli.py"],
    "safety": [T / "cli" / "test_safety.py"],
    "suite": [T / "cli" / "test_suite_tail.py"],   # F1 work dir, else SKIP
    "loops": [T / "patterns" / "test_loop_graph.py", "--moves", "10"],
    "export": [T / "export" / "test_export_demo.py"],
    "stil": [T / "export" / "test_stil.py"],
    "cfgtest": [T / "cfgtest" / "test_cfgtest_demo.py"],
    "sat": [T / "sat" / "test_untestable.py"],
    "oracle": [T / "sim" / "test_kernel_oracle.py"],
    "powerup": [T / "sim" / "test_powerup.py"],
    "guards": [T / "model" / "test_model_guards.py"],
    "suiteopts": [T / "cli" / "test_suite_opts.py"],
    "memtest": [T / "memtest" / "test_memtest.py"],   # without autoMBIST / nextpnr: SKIP
}
FULL = {
    "r1": [T / "patterns" / "regress_demo.py", "--level", "R1"],
    "model_full": [T / "model" / "test_model_demo.py"],
    "rtl": [T / "rtl" / "test_icarus_replay.py"],
    "r2": [T / "patterns" / "regress_demo.py", "--level", "R2"],
    "fabrics": [T / "fabrics" / "test_fabrics.py"],
    "run": [T / "cli" / "test_run.py"],
    "cfgtest_full": [T / "cfgtest" / "test_cfgtest_demo.py", "--full"],
}
EXTRA = {   # by name only: R2 on the pure-Python router (FABTEST_NATIVE=0), about 25 min;
    # cutfix: route --opt cutfix=1 native = Python on F1 (local work dir, else SKIP)
    "r2_python": ["--env", "FABTEST_NATIVE=0", T / "patterns" / "regress_demo.py", "--level", "R2"],
    "cutfix": [T / "patterns" / "cutfix_check.py"],
    # drop: faultsim --drop against full mode, and drop-mode append (F1 work dir; unit part always)
    "drop": [T / "cli" / "test_drop.py"],
}


# no FABulous project, no yosys, no local data: numpy, pybind11, python-sat and a C compiler
CI = ["vectors", "fgrade", "wioreg", "rfproto", "brproto", "sat", "oracle", "powerup", "guards", "stil", "suiteopts"]


def main() -> None:
    args = sys.argv[1:]
    tests = dict(QUICK, **FULL) if "--full" in args else dict(QUICK)
    if "--ci" in args:
        tests = {n: QUICK[n] for n in CI}
    names = [a for a in args if not a.startswith("--")]
    if names:
        allt = dict(QUICK, **FULL, **EXTRA)
        tests = {n: allt[n] for n in names}
    res = {}
    for n, cmd in tests.items():
        t0 = time.time()
        env = dict(os.environ)
        if cmd and cmd[0] == "--env":
            k, v = cmd[1].split("=", 1)
            env[k] = v
            cmd = cmd[2:]
        r = subprocess.run([sys.executable, *map(str, cmd)], capture_output=True, text=True, env=env)
        last = (r.stdout.strip().splitlines() or [""])[-1]
        res[n] = "SKIP" if r.returncode == SKIP else "PASS" if r.returncode == 0 else "FAIL"
        print(f"{res[n]} {n:10s} {time.time() - t0:6.0f} s  {last}", flush=True)
        if res[n] == "FAIL":
            print((r.stdout + r.stderr)[-3000:])
    v = list(res.values())
    print(f"run_all: {v.count('PASS')} of {len(v)} pass" + (f", {v.count('SKIP')} skipped" if "SKIP" in v else ""))
    sys.exit(0 if "FAIL" not in v else 1)


if __name__ == "__main__":
    main()
