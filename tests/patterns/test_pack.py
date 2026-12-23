#!/usr/bin/env python3
"""The bin assignment of fabtest pack (pack._solve) on made-up routes: every solver, and CP-SAT
stopped before it has a solution, gives routes that agree on every mux of a config.

  python3 tests/patterns/test_pack.py
"""
from __future__ import annotations

import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import common  # noqa: E402,F401  (puts src on the path)
from fabtest.patterns.config import pack  # noqa: E402


def main() -> int:
    rng = random.Random(1)
    K = 3
    cand = {((f"m{i}", 0), b): {("mux", rng.randrange(12)): rng.randrange(3) for _ in range(3)}
            for i in range(60) for b in range(K)}
    bad = []
    for solver, limit in (("greedy", 5), ("cpsat", 5), ("cpsat", 1e-9), ("hint", 5), ("hint", 1e-9)):
        out, how = pack._solve(cand, lambda _k: 5, K, limit, solver)
        if not any(out):
            bad.append(f"{solver}, {limit} s: nothing packed ({how})")
        for b, keys in enumerate(out):
            sel: dict = {}
            for key in keys:
                for m, c in cand[(key, b)].items():
                    if sel.setdefault(m, c) != c:
                        bad.append(f"{solver}, {limit} s: config {b} sets {m} twice")
        flat = [k for keys in out for k in keys]
        if len(flat) != len(set(flat)):
            bad.append(f"{solver}, {limit} s: a target in two configs")
    for b in bad:
        print("test_pack:", b)
    print(f"test_pack: {'FAIL' if bad else 'pass'}")
    return bool(bad)


if __name__ == "__main__":
    sys.exit(main())
