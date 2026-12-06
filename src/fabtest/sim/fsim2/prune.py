"""Fault pruning for drop-mode fault simulation (FABTEST_PRUNE=1, off by default).

Under one config, most (fault, config) pairs cannot change a sampled output: the fault's net
is held at its stuck value by the loaded configuration (class N), or no path of non-constant
nets leads from it to a sampled pad (class U). Their status is the fault-free lane's: P when
the fault-free outputs show X at a sample, else U. Only the other pairs are simulated by the
fastsim kernel, which stays the referee and is not changed.

Per config: one fault-free kernel run (W = 1) with the net dump gives the configuration
latches' values after the run (a latch whose enable is 0 holds its value: a constant of the
config) and the fault-free status; one fault-free run over the load rows shows whether any
flop is clocked during the load (its D / E fan-in then joins the configuration path).
prune.c propagates the constants and classifies the faults. A fault in the fan-in of a
latch E / D or a flop clock is always simulated (it can change what is loaded).

Checked against stored statuses with results/s4/prunecheck.py (exp/speed); every build with
pruning on can re-simulate a seeded share of the pruned pairs (FABTEST_PRUNE_CANARY, per mille).
"""
from __future__ import annotations

import ctypes
import os
import subprocess
from pathlib import Path

import numpy as np

from fabtest import util
from fabtest.paths import BUILD

SRC = Path(__file__).resolve().parent / "prune.c"
LIBDIR = BUILD / "fsim2"
CFLAGS = ["-O3", "-march=native", "-shared", "-fPIC"]
AND, OR, NOT, BUF, LATCH, DFF = 0, 1, 2, 3, 4, 5
_LIB = None


def enabled() -> bool:
    return os.environ.get("FABTEST_PRUNE", "0") not in ("", "0")


def _lib():
    global _LIB
    if _LIB is None:
        cc = os.environ.get("CC", "gcc")

        def build(tmp: Path) -> None:
            subprocess.run([cc, *CFLAGS, "-o", str(tmp), str(SRC)], check=True)
        path = util.built(LIBDIR, "libprune", ".so", [SRC.read_bytes(), cc, util.compiler_version(cc),
                                                      " ".join(CFLAGS), util.machine_key()], build)
        _LIB = ctypes.CDLL(str(path))
        _LIB.prune_classify.restype = ctypes.c_int
    return _LIB


def _static(nl):
    """Per netlist: cells in rank order, driver per net, configuration-path seeds."""
    st = getattr(nl, "_prune_static", None)
    if st is not None:
        return st
    T, A, B, C, O = nl.type, nl.a, nl.b, nl.c, nl.out
    order = np.ascontiguousarray(np.argsort(nl.rank, kind="stable"), dtype=np.int32)
    driver = np.full(nl.n_nets, -1, dtype=np.int32)
    driver[O] = np.arange(nl.n_cells, dtype=np.int32)
    lat = np.nonzero(T == LATCH)[0]
    dff = np.nonzero(T == DFF)[0]
    st = nl._prune_static = {"order": order, "driver": driver, "lat": lat, "dff": dff,
                             "lat_q": O[lat], "lat_e": A[lat], "dff_c": A[dff]}
    return st


def _fanin(nl, seeds: np.ndarray, driver: np.ndarray) -> np.ndarray:
    """Mask of the combinational fan-in of seeds (through AND / OR / NOT / BUF)."""
    T, A, B = nl.type, nl.a, nl.b
    mask = np.zeros(nl.n_nets, dtype=np.uint8)
    stack = [int(x) for x in seeds if x >= 0]
    for x in stack:
        mask[x] = 1
    while stack:
        i = int(driver[stack.pop()])
        if i < 0:
            continue
        t = int(T[i])
        if t in (LATCH, DFF):
            continue
        for p in ((int(A[i]), int(B[i])) if t in (AND, OR) else (int(A[i]),)):
            if p >= 0 and not mask[p]:
                mask[p] = 1
                stack.append(p)
    return mask


def _run1(nl, st, nrows: int, sample, outs, limit_factor: int, dump=None):
    """One fault-free kernel run (W = 1) over the first nrows rows: (res, gold)."""
    from fabtest.sim.fastsim import fastsim
    lib = fastsim.build_lib()
    lib.run_config.restype = ctypes.c_int
    p = fastsim._p
    in_nets = np.array([nl.port_bits[n] for n in st.in_names], dtype=np.int32)
    rows = np.ascontiguousarray(np.asarray(st.rows)[:nrows], dtype=np.uint8)
    sample = np.ascontiguousarray(sample, dtype=np.uint8)
    outs = np.ascontiguousarray(outs, dtype=np.int32)
    res = np.zeros(64, dtype=np.uint8)
    gold = np.zeros(max(1, int(sample.sum()) * len(outs)), dtype=np.uint8)
    z = np.zeros(1, dtype=np.int32)
    if dump is not None:
        lib.set_dump(p(dump[0]), p(dump[1]))
    try:
        rc = lib.run_config(nl.n_nets, nl.n_cells, 1, p(nl.type), p(nl.a), p(nl.b), p(nl.c), p(nl.out),
                            p(nl.rank), p(nl.rd_off), p(nl.rd_idx), p(nl.dff_slot), nl.n_dff,
                            p(nl.const_net), p(nl.const_val), nl.n_const,
                            len(in_nets), p(in_nets), nrows, p(rows), p(sample), len(outs), p(outs),
                            0, p(z), p(z), p(res), p(gold), ctypes.c_long(limit_factor * nl.n_cells))
    finally:
        if dump is not None:
            lib.set_dump(None, None)
    if rc != 0:
        raise RuntimeError(f"fsim2.prune: {st.name}: the fault-free lane did not settle")
    return res, gold


def classify(nl, st, items: list[tuple[int, int]], limit_factor: int, ncfg: int) -> tuple[np.ndarray, str]:
    """Classes of the faults items [(net bit, polarity)] under stimulus st (prune.c: 0 pruned,
    1 K, 2 C, 3 V) and the fault-free lane's status (P / U). ncfg: rows of the load."""
    from fabtest.sim.fastsim import fastsim
    S = _static(nl)
    h = np.zeros(nl.n_nets, dtype=np.uint64)
    lo = np.zeros(nl.n_nets, dtype=np.uint64)
    outs0 = np.array([nl.port_bits[n] for n in st.out_names], dtype=np.int32)
    nrows = int(np.asarray(st.rows).shape[0])
    res, _g = _run1(nl, st, nrows, st.sample, outs0, limit_factor, dump=(h, lo))
    free_status = "P" if res[0] & 2 else "U"
    one = np.uint64(1)
    h1, l1 = (h & one).astype(np.int8), (lo & one).astype(np.int8)
    v = np.where(h1 & l1, -1, np.where(h1, 1, 0)).astype(np.int8)
    val = np.full(nl.n_nets, -1, dtype=np.int8)
    for n, cv in zip(nl.const_net.tolist(), nl.const_val.tolist()):
        if cv in (0, 1):
            val[n] = cv
    hold = (v[S["lat_e"]] == 0) & (v[S["lat_q"]] >= 0)   # enable 0 at the end: the latch holds
    val[S["lat_q"][hold]] = v[S["lat_q"]][hold]
    # configuration path: latch E / D, flop clocks, and D / E of flops clocked in the load
    _r, gold = _run1(nl, st, ncfg, np.ones(ncfg, dtype=np.uint8), S["dff_c"], limit_factor)
    clocked = (gold.reshape(ncfg, len(S["dff_c"])) != 0).any(axis=0)
    seeds = np.concatenate([S["lat_e"], nl.b[S["lat"]], S["dff_c"],
                            nl.b[S["dff"][clocked]], nl.c[S["dff"][clocked]]])
    key = ("_prune_k", int(clocked.sum()), hash(clocked.tobytes()))
    kmask = getattr(nl, "_prune_kmask", {}).get(key)
    if kmask is None:
        kmask = _fanin(nl, seeds, S["driver"])
        nl.__dict__.setdefault("_prune_kmask", {})[key] = kmask
    outs = np.array([nl.port_bits[n] for n in st.out_names], dtype=np.int32)
    fnet = np.array([b for b, _ in items] or [0], dtype=np.int32)
    fpol = np.array([p for _, p in items] or [0], dtype=np.int32)
    cls = np.zeros(max(1, len(items)), dtype=np.uint8)
    p = fastsim._p
    rc = _lib().prune_classify(nl.n_nets, nl.n_cells, p(nl.type), p(nl.a), p(nl.b), p(nl.c), p(nl.out),
                               p(S["order"]), p(val), p(kmask), p(S["driver"]), len(outs), p(outs),
                               len(items), p(fnet), p(fpol), p(cls))
    if rc != 0:
        raise RuntimeError(f"fsim2.prune: classify failed ({rc})")
    return cls[:len(items)], free_status


