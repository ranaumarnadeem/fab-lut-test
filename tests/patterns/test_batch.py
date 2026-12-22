#!/usr/bin/env python3
"""route --opt batch=P (patterns/config/batch.py) on F1 with the recommended options.

The target shares are disjoint and together the open codes; batch=1 is the sequential router;
batch=4 gives the same configs, log and search state twice, at least as many configs as asked for
or a stall, with every bias tried once; a batchtail follows the batches. SKIP without F1.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import ROOT, SKIP  # noqa: E402


def main() -> None:
    import tomllib
    from fabtest import pipeline, spec
    from fabtest.patterns.config import batch, fab_router as fr
    works = sorted(p for p in (ROOT / "build" / "fabtest").glob("F1-*") if (p / "spec.json").exists())
    if not works:
        print("test_batch: SKIP (no F1 work dir)")
        sys.exit(SKIP)
    work = works[0]
    opts = tomllib.loads((ROOT / "src/fabtest/suites/recommended.toml").read_text())["opts"]
    sp = spec.load(work)
    ff = pipeline.model(sp)
    pipeline.apply_caps(ff, sp)
    fr.CHAINS, fr.SR_PULSE, fr.MEM_INIT = 2, 1, 1
    fails = 0

    def check(name: str, ok: bool, note: str = "") -> None:
        nonlocal fails
        fails += not ok
        print(f"  {name}: {'ok' if ok else 'FAIL'} {note}", flush=True)
    work_ = {(("a", y), o, k): set(range(k + 1)) for y in range(5) for o in "pqr" for k in range(3)}
    work_[(("a", 0), "p", 0)] = set()
    for turn in range(3):
        sh = batch.split(work_, 4, turn)
        keys = [k for s in sh for k in s]
        check(f"shares, turn {turn}", len(keys) == len(set(keys)) and set(keys) == {k for k, v in work_.items() if v})
    biases, build = [], batch.build

    def spy(g, arr, ow, hist, bs, seed):
        biases.extend(bs)
        return build(g, arr, ow, hist, bs, seed)
    batch.build = spy

    def route(n: int, **kw) -> tuple[str, int]:
        fr.OPTS = {**opts, **kw}
        cs, ow, total, log, hist = fr.route_all(ff, n, verbose=False, seed=lambda cfg, b: fr.backbone(cfg, b))
        left = sum(len(v) for v in ow.values())
        return json.dumps([cs, log, fr.route_state(ff, hist)], sort_keys=True), total - left, len(cs)
    a, b = route(3), route(3, batch=1)
    check("batch=1 is the sequential router", a == b and not biases)
    c = route(8, batch=4)
    first = list(biases)
    biases.clear()
    d = route(8, batch=4)
    check("batch=4 twice", c == d and first == biases, f"{c[2]} configs, {c[1]} items")
    check("each bias once", len(set(first)) == len(first), str(first))
    biases.clear()
    e = route(6, batch=4, batchtail=2)
    check("batchtail=2", len(biases) == 4 and e[2] == 6, f"{e[2]} configs, {e[1]} items")
    print(f"test_batch: {'pass' if not fails else 'FAIL'} ({fails} failures)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
