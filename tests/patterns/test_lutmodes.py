#!/usr/bin/env python3
"""T2 LUT modes (patterns/config/lutmodes.py) on F1: per option set, 2 configs routed with
--mem-init, the markers present, every config passing the gate-level fault-free check, and
(for comb) the configs equal to the plain route except for "__comb".

  python3 tests/patterns/test_lutmodes.py [--work F1_WORK_DIR]

Default work dir: $FABTEST_F1_WORK, else build/fabtest/F1-* of this checkout; exit 77 (SKIP)
when none has a synthesized netlist. Scratch runs go to build/tests/lutmodes (not results/).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from common import BUILD, SKIP, TEST_RUNS  # noqa: E402

CASES = [   # (opts, marker that must appear in some config, or None)
    ({}, None),
    ({"comb": 2}, "__comb"),
    ({"en": 1}, None),
    ({"carry": 1}, "__ci"),
    ({"carry": 1, "carrysv": 1}, "__ci"),
    ({"carry": 1, "carrylate": 1, "en": 1, "enfix": 1}, "__ci"),
    ({"carry": 1, "carrylate": 2}, "__ci"),   # F1: no pin fails, so the same configs as carry1
    ({"m8": 1}, "__m8"),
    ({"srmix": 1, "en": 1}, None),
]


def work_dir(argv) -> Path | None:
    import os
    if "--work" in argv:
        return Path(argv[argv.index("--work") + 1])
    if os.environ.get("FABTEST_F1_WORK"):
        return Path(os.environ["FABTEST_F1_WORK"])
    c = sorted((BUILD / "fabtest").glob("F1-*"))
    return c[0] if c else None


def main(argv) -> int:
    w = work_dir(argv)
    if w is None or not (w / "synth" / "netlist.json").exists():
        print("test_lutmodes: SKIP (no F1 work dir with a netlist)")
        return SKIP
    from fabtest import pipeline, spec as specmod
    from fabtest.sim import stimuli
    from fabtest.sim.fastsim import fastsim
    spec = specmod.load(w)
    ff = pipeline.model(spec)
    nl = fastsim.Netlist("fabtest", w / "synth" / "netlist.json")
    fails, plain, got = 0, None, {}
    for opts, marker in CASES:
        name = "plain" if not opts else "_".join(f"{k}{v}" for k, v in opts.items())
        run = TEST_RUNS / "lutmodes" / name
        pipeline.route(spec, run, 2, mem_init=True, opts=opts, ff=ff)
        data = json.loads((run / "configs.json").read_text())
        if plain is None:
            plain = data["configs"]
        got[name] = data["configs"]
        stims = stimuli.build_stims(ff, run / "configs.json", quiet=True)
        res = fastsim.fault_free(nl, stims, 1)
        bad = [s for s, e in res.items() if e is not None]
        seen = marker is None or any(marker in s for c in data["configs"] for s in c.values())
        same = True
        if "comb" in opts:
            strip = [{t: {k: v for k, v in s.items() if k != "__comb"} for t, s in c.items()} for c in data["configs"]]
            same = strip == plain
        if opts.get("carrylate") == 2:
            same = data["configs"] == got.get("carry1")
        ok = not bad and seen and same
        fails += not ok
        print(f"  {name:14s} {'ok' if ok else 'FAIL'}  fault-free failures {bad}  marker {marker}: {seen}"
              + ("" if "comb" not in opts and opts.get("carrylate") != 2 else f"  same routes: {same}"))
    print(f"test_lutmodes: {'pass' if not fails else f'{fails} failures'}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
