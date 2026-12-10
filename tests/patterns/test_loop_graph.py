#!/usr/bin/env python3
"""The incremental loop check (native and Python LoopGraph, as model/fabric.break_loops
uses them) finds the same first loop as a full rebuild (fabric.cycles), on the demo with
v3 config 0 and random mux moves.

  python3 tests/patterns/test_loop_graph.py [--moves 25] [--flips 300]
"""
from __future__ import annotations

import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import SETS, demo_work  # noqa: E402


def resumed_search(trials: int = 2000) -> list:
    """Small random graphs, one node of the loop changed at a time (what a repair move does,
    where the native search resumes), sometimes another node: the same loop as the Python twin,
    which always searches from the start, in the same order."""
    from fabtest import native
    from fabtest.sim import graph
    if native.load() is None:
        return []
    rnd = random.Random(11)
    for trial in range(trials):
        n = rnd.randrange(2, 24)

        def some():
            return [rnd.randrange(n) for _ in range(rnd.choice((0, 1, 1, 1, 2, 2, 3)))]
        succ = [some() for _ in range(n)]
        py, nat = graph.LoopGraph(succ), native.load().LoopGraph(succ)
        for step in range(40):
            want, got = py.first_cycle(), nat.first_cycle()
            if got != want:
                return [f"resumed search, trial {trial} step {step}: {got}, from the start {want}"]
            inside = want and rnd.random() < 0.85
            for _ in range(1 if rnd.random() < 0.9 else 2):
                v = rnd.choice(want) if inside else rnd.randrange(n)
                s = some()
                py.set_succ(v, s)
                nat.set_succ(v, s)
    return []


def main() -> None:
    moves =int(sys.argv[sys.argv.index("--moves") + 1]) if "--moves" in sys.argv else 25
    flips = int(sys.argv[sys.argv.index("--flips") + 1]) if "--flips" in sys.argv else 300
    from fabtest import native, spec
    from fabtest.model.fabric import _deps
    from fabtest.model.generic import GenericFabric
    from fabtest.sim import graph, stimuli
    ff = GenericFabric(spec.load(demo_work()))
    sels, _, luts = stimuli.config_setup(ff, json.loads(SETS["v3"].read_text()), 0)
    for t in ff.tiles:
        for o in ff.real(t):
            sels[t].setdefault(o, 0)
    d = {n: _deps(op, a) for n, op, a in ff.ops(sels)}
    names = sorted(d)
    idx = {n: j for j, n in enumerate(names)}
    succ = [[idx[p] for p in d[n] if p in idx] for n in names]
    impl = {"python": graph.LoopGraph(succ)}
    if native.load() is not None:
        impl["native"] = native.load().LoopGraph(succ)
    muxes = [(t, o) for t in ff.tiles for o in ff.real(t)]
    rnd = random.Random(5)
    fails, loops = resumed_search(), 0
    for step in range(moves + 1):
        full = ff.cycles(sels)
        want = full[0] if full else set()
        loops += bool(full)
        for name, lg in impl.items():
            got = {names[j] for j in lg.first_cycle()}
            if got != want:
                fails.append(f"step {step} {name}: {len(got)} nets, full rebuild {len(want)}")
        t, o = rnd.choice(muxes)
        m = ff.MT(t)[o]
        k = rnd.randrange(m.fan_in)
        sels[t][o] = k
        s = m.inputs[k]
        src = None if s.kind == "const" else idx.get(ff.canon(t, s.net))
        for lg in impl.values():
            lg.set_succ(idx[ff.canon(t, m.net)], [] if src is None else [src])
    # break_loops on this config: the native next_move, the Python twin and (FABTEST_LOOP_CHECK=1,
    # per move) the min over the loop's tuples pick the same muxes, so the logs and selects are equal
    import os
    for _ in range(flips):   # more random moves, for more loops to repair
        t, o = rnd.choice(muxes)
        sels[t][o] = rnd.randrange(ff.MT(t)[o].fan_in)
    start = {t: dict(s) for t, s in sels.items()}
    made = {"python": graph.LoopGraph}
    if native.load() is not None:
        made["native"] = native.load().LoopGraph
    orig, results = graph.loop_graph, {}
    try:
        for name, cls in made.items():
            graph.loop_graph = cls
            if name == "native":
                os.environ["FABTEST_LOOP_CHECK"] = "1"
            else:
                os.environ.pop("FABTEST_LOOP_CHECK", None)
            cur = {t: dict(s) for t, s in start.items()}
            results[name] = (ff.break_loops(cur, max_moves=4000), cur)
    finally:
        graph.loop_graph = orig
    repaired = len(next(iter(results.values()))[0])
    if not repaired:
        fails.append("break_loops: no loop to repair in the start config")
    ref = next(iter(results.values()))
    for name, got in results.items():
        if got != ref:
            fails.append(f"break_loops {name}: moves or selects differ from {next(iter(results))}")
        if ff.cycles(got[1]):
            fails.append(f"break_loops {name}: loops left")
    for f in fails[:10]:
        print("  FAIL " + f)
    print(f"test_loop_graph: {'pass' if not fails else 'FAIL'} ({moves} moves, {loops} with a loop, "
          f"{repaired} repair moves, {', '.join(impl)})")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
