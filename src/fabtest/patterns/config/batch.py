"""route --opt batch=P: P configs routed at the same time, each on its own set of targets.

Two configs never conflict with each other (one code per mux, no loop: both hold inside one
config). Routed from the same state they only repeat each other, so the open codes are split into
P disjoint sets (split) and each process covers its own. The fill of the free muxes still prefers
any open code. The configs are merged in index order (fab_router.route_all: commit), so the result
depends on P and not on which process ends first.
"""
from __future__ import annotations

import multiprocessing as mp
import zlib
from collections import defaultdict

_JOB = None   # (graph, model, open work, hist, seed, biases) for the forked workers


def split(open_work: dict, p: int, turn: int) -> list[dict]:
    """p disjoint shares of the open codes: a mux's code of rank r (most open items first) goes
    to share (r + tile hash + turn) mod p, so a mux with several open codes is a target in
    several configs and neighbouring tiles' last codes are not all in one. turn (the batch
    number) moves every code on: with p equal to the period of the config kinds (carry, EN,
    ..) a code would else meet the same kind each time."""
    by_mux = defaultdict(list)
    for (t, o, k), v in open_work.items():
        if v:
            by_mux[(t, o)].append((-len(v), k))
    out: list[dict] = [{} for _ in range(p)]
    for (t, o), ks in by_mux.items():
        h = zlib.crc32(repr(t).encode()) + turn
        for r, (_n, k) in enumerate(sorted(ks)):
            out[(r + h) % p][(t, o, k)] = open_work[(t, o, k)]
    return out


def _one(j: int):
    from fabtest.patterns.config import fab_router as fr, observe
    g, arr, open_work, hist, seed, biases = _JOB
    fr._PHASE.clear()
    learn = g.__dict__.setdefault("_learn", {"n": 0, "obs": defaultdict(int), "code": defaultdict(int)})
    n0, old = learn["n"], {k: dict(learn[k]) for k in ("obs", "code")}
    mine = split(open_work, len(biases), biases[0] // len(biases))[j]
    scores = None
    if int(fr.opt("bestof")) > 1:
        sels, shown, scores = observe.best_of(g, arr, mine, hist, biases[j], seed, int(fr.opt("bestof")), open_work)
    else:
        sels = fr.build_config(g, mine, hist, biases[j], seed, open_work)
        tp = fr.time.perf_counter()
        shown = fr.grade_as_driven(arr, sels)
        fr._phase("grade", tp)
    hit = {key: items & open_work[key] for key, items in shown.items() if open_work.get(key)}
    delta = {k: {i: v - old[k].get(i, 0) for i, v in learn[k].items() if v != old[k].get(i, 0)} for k in old}
    return ((sels, {k: v for k, v in hit.items() if v}, getattr(g, "last_used", None), getattr(g, "last_seed", None),
             getattr(g, "last_rlog", None), scores, dict(fr._PHASE)), (learn["n"] - n0, delta))


def build(g, arr, open_work: dict, hist: dict, biases, seed) -> list:
    """The configs of the biases, each from the state as it is now, one forked process each:
    per config (selects, open items shown, observed codes, backbone log, route log, bestof
    scores, phase times), in order. Their observation counts (observe.learn) are added to g's."""
    from fabtest.patterns.config import fab_router as fr
    global _JOB
    fr._native_router(g)   # built once, before the fork
    _JOB = (g, arr, open_work, hist, seed, biases)
    try:
        with mp.get_context("fork").Pool(len(biases)) as pool:
            res = pool.map(_one, range(len(biases)), chunksize=1)
    finally:
        _JOB = None
    learn = g.__dict__.setdefault("_learn", {"n": 0, "obs": defaultdict(int), "code": defaultdict(int)})
    for _r, (n, delta) in res:
        learn["n"] += n
        for k, d in delta.items():
            for i, v in d.items():
                learn[k][i] += v
    return [r for r, _ in res]
